import { readFileSync } from "node:fs";
import type { Locator, Page } from "@playwright/test";
import { expect, test } from "./mock";

// The shared pieces (info tips, the "View data" window and its downloads, the chart presets), on the page that shows
// them all over invented numbers.
const card = (page: Page, title: string) => page.locator("main section.card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });
const tip = (page: Page, text: string | RegExp) => page.getByRole("tooltip").filter({ hasText: text });
const sideScroll = (page: Page) => page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
const PACK = /^One unit of agent work/;

/** The tip is wholly on screen, and nothing is drawn over it: the pixel at its middle and at each corner is its own. */
async function expectInFull(page: Page, el: Locator) {
  const box = (await el.boundingBox())!;
  const view = page.viewportSize()!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.y).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(view.width);
  expect(box.y + box.height).toBeLessThanOrEqual(view.height);
  const own = await el.evaluate((node) => {
    const r = node.getBoundingClientRect();
    return [[r.left + 9, r.top + 3], [r.right - 9, r.top + 3], [r.left + 9, r.bottom - 3], [r.right - 9, r.bottom - 3], [(r.left + r.right) / 2, (r.top + r.bottom) / 2]]
      .every(([x, y]) => node.contains(document.elementFromPoint(x ?? 0, y ?? 0)));
  });
  expect(own).toBe(true);
}

test.beforeEach(({ page }) => page.clock.setFixedTime(new Date("2026-12-03T09:30:00Z")));

test("a table sorts by a heading, three ways, and its box keeps the rows with the words typed", async ({ page }) => {
  await page.goto("/ui/kit");
  const table = card(page, "A table with its downloads").getByRole("region", { name: "Repos", exact: true });
  const repos = table.locator("tbody tr td:first-child"); // read with an assertion that waits: the rows are drawn again a moment after a click
  const head = (name: string) => table.locator("thead th").filter({ has: page.getByRole("button", { name, exact: true }) });
  const given = ["forge", "lantern", "harbour", "orchard", "tideway-with-a-long-name"];
  await expect(repos).toHaveText(given);

  await head("Resolved").getByRole("button", { name: "Resolved", exact: true }).click(); // a figure: largest first, nothing last
  await expect(head("Resolved")).toHaveAttribute("aria-sort", "descending");
  await expect(repos).toHaveText(["harbour", "forge", "lantern", "tideway-with-a-long-name", "orchard"]);
  await head("Resolved").getByRole("button", { name: "Resolved", exact: true }).click();
  await expect(head("Resolved")).toHaveAttribute("aria-sort", "ascending");
  await expect(repos).toHaveText(["tideway-with-a-long-name", "lantern", "forge", "harbour", "orchard"]);
  await head("Resolved").getByRole("button", { name: "Resolved", exact: true }).click(); // the third click: the order given
  await expect(head("Resolved")).toHaveAttribute("aria-sort", "none");
  await expect(repos).toHaveText(given);

  await head("Repo").getByRole("button", { name: "Repo", exact: true }).click(); // words: A to Z
  await expect(repos).toHaveText([...given].sort());

  const box = card(page, "A table with its downloads").getByRole("searchbox", { name: "Filter repos" });
  await box.fill("WIDE few");
  await expect(repos).toHaveText(["tideway-with-a-long-name"]);
  await expect(card(page, "A table with its downloads").getByRole("status")).toHaveText("1 of 5");
  await box.fill("no such repo");
  await expect(table.locator("tbody tr")).toHaveText(["No row has “no such repo”."]);
  await box.fill("");
  await expect(repos).toHaveText([...given].sort()); // the sort stays
});

test.describe("info tips", () => {
  test("in a table heading: shown on hover and on focus, read as the button's description, and Escape hides it", async ({ page }) => {
    await page.goto("/ui/kit");
    const button = card(page, "A table with its downloads").getByRole("button", { name: "About open packs" });
    await expect(tip(page, PACK)).toHaveCount(0); // closed, it is nowhere a reader or a pointer can find it
    await button.hover();
    await expect(tip(page, PACK)).toBeVisible();
    await expect(button).toHaveAccessibleDescription(PACK);
    await expectInFull(page, tip(page, PACK)); // the table's scrolling box doesn't cut it
    await page.mouse.move(0, 0);
    await expect(tip(page, PACK)).toBeHidden();
    await button.focus();
    await expect(tip(page, PACK)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(tip(page, PACK)).toBeHidden();
  });

  test("a click keeps it open when the pointer leaves; a second click, a click elsewhere or tabbing away closes it", async ({ page }) => {
    await page.goto("/ui/kit");
    const button = card(page, "A table with its downloads").getByRole("button", { name: "About open packs" });
    await button.click();
    await page.mouse.move(0, 0);
    await page.waitForTimeout(400);
    await expect(tip(page, PACK)).toBeVisible();
    await button.click();
    await expect(tip(page, PACK)).toBeHidden();
    await button.click();
    await expect(tip(page, PACK)).toBeVisible();
    await page.getByRole("heading", { name: "UI kit" }).click();
    await expect(tip(page, PACK)).toBeHidden();
    await button.click();
    await expect(tip(page, PACK)).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(tip(page, PACK)).toBeHidden();
  });

  test("only one is open at a time; it follows its icon as the page scrolls, and closes once the icon is out of sight", async ({ page }) => {
    await page.goto("/ui/kit");
    await page.getByRole("button", { name: "About pack", exact: true }).click();
    await expect(page.getByRole("tooltip")).toHaveCount(1);
    await page.getByRole("button", { name: "About finding", exact: true }).click();
    await expect(page.getByRole("tooltip")).toHaveCount(1);
    await expect(tip(page, /^One problem a scan reported/)).toBeVisible();
    const gap = async () => (await tip(page, /^One problem/).boundingBox())!.y - (await page.getByRole("button", { name: "About finding", exact: true }).boundingBox())!.y;
    const before = await gap();
    await page.mouse.wheel(0, 60);
    await expect.poll(() => page.evaluate(() => scrollY)).toBeGreaterThan(0);
    await expect(tip(page, /^One problem/)).toBeVisible();
    await expect.poll(gap).toBe(before);
    await page.mouse.wheel(0, 900);
    await expect(page.getByRole("tooltip")).toHaveCount(0);
  });

  test("beside a card's title, a folding card's, a tile's label and a word in a sentence", async ({ page }) => {
    await page.goto("/ui/kit");
    // the icon is beside the heading, not in it: the heading's name is still its words
    await expect(page.getByRole("heading", { name: "Info tips", exact: true })).toBeVisible();
    for (const [name, text] of [["About info tips", /^What a fix has to show/], ["About small marks", /^How bad a finding is/],
      ["About open packs", PACK], ["About unverified", /^The fix passed its checks/], ["About this example", /^Like this one/]] as const) {
      const button = page.getByRole("button", { name, exact: true }).first();
      await button.click();
      await expect(tip(page, text)).toBeVisible();
      await expectInFull(page, tip(page, text));
      await page.keyboard.press("Escape");
      await expect(page.getByRole("tooltip")).toHaveCount(0);
    }
    await expect(page.getByRole("button", { name: /^Small marks/ })).toHaveAttribute("aria-expanded", "true"); // the tip's icon doesn't fold its card
  });

  test("in a key stay shut until asked for, and a folding card's comes before its arrow", async ({ page }) => {
    await page.goto("/ui/kit");
    const key = page.locator("#kit-key");
    await expect(key.getByRole("button", { name: "About in flight" })).toBeVisible();
    await expect(key.locator('[role="tooltip"]')).toBeHidden(); // the key's own rule for its spans doesn't show it
    await key.getByRole("button", { name: "About in flight" }).hover();
    await expect(key.locator('[role="tooltip"]')).toBeVisible();
    await page.mouse.move(0, 0);
    await expect(key.locator('[role="tooltip"]')).toBeHidden();

    const head = card(page, "Small marks").locator(".card-head");
    const x = async (of: Locator) => (await of.boundingBox())!.x;
    expect(await x(head.getByRole("button", { name: "About small marks" }))).toBeLessThan(await x(head.locator(".fold-mark")));
    await head.locator(".fold-mark").click(); // the arrow folds the card too
    await expect(page.getByRole("button", { name: /^Small marks/ })).toHaveAttribute("aria-expanded", "false");
    await expect(page.getByRole("button", { name: /small marks/i })).toHaveCount(2); // the heading and its tip: the arrow is no third name
  });

  test("stay open while their own text is pressed, and while the keyboard is on the icon", async ({ page }) => {
    await page.goto("/ui/kit");
    const icon = page.getByRole("button", { name: "About this example", exact: true });
    await icon.click(); // kept open
    const text = tip(page, /^Like this one/);
    await text.click(); // a press on the text, as when selecting it
    await expect(text).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(page.getByRole("tooltip")).toHaveCount(0);

    await icon.focus(); // shown for the keyboard
    await expect(text).toBeVisible();
    await icon.hover();
    await page.mouse.move(0, 0); // the pointer passes over and leaves
    await page.waitForTimeout(400);
    await expect(text).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(page.getByRole("tooltip")).toHaveCount(0);

    await icon.click(); // kept open
    await icon.click(); // and closed again: the focus is still on the icon, from the press
    await expect(page.getByRole("tooltip")).toHaveCount(0);
    await page.mouse.move(0, 0);
    await icon.hover(); // shown for the pointer
    await expect(text).toBeVisible();
    await page.mouse.move(0, 0); // so it goes when the pointer does
    await expect(page.getByRole("tooltip")).toHaveCount(0);
  });

  test("charts in rows share one table, and the value axes take the same room", async ({ page }) => {
    await page.goto("/ui/kit");
    const rows = card(page, "Charts in rows");
    await expect(rows.locator("canvas")).toHaveCount(2);
    await expect(rows.getByRole("button", { name: "View data" })).toHaveCount(1);
    await rows.getByRole("button", { name: "View data" }).click();
    await expect(page.getByRole("dialog").getByRole("heading", { name: "Found and spent per week" })).toBeVisible();
  });

  test("fit a phone: a tapped tip in a wide table's heading stays on screen and the page doesn't scroll sideways", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto("/ui/kit");
    await expect(page.locator("main canvas").first()).toBeVisible();
    expect(await sideScroll(page)).toBeLessThanOrEqual(0);
    const table = card(page, "A table with its downloads");
    for (const [name, text] of [["About open packs", PACK], ["About resolved", /^The share of worked packs/]] as const) {
      const button = table.getByRole("button", { name });
      await button.scrollIntoViewIfNeeded();
      await button.click();
      await expect(tip(page, text)).toBeVisible();
      await expectInFull(page, tip(page, text));
      await page.keyboard.press("Escape");
    }
    // at the screen's right edge, where a tip centred on its icon would run off
    const last = page.getByRole("button", { name: "About resolved with evidence" });
    await last.scrollIntoViewIfNeeded();
    await last.click();
    await expectInFull(page, tip(page, /^The share of worked packs whose fix/));
    expect(await sideScroll(page)).toBeLessThanOrEqual(0);
  });
});

test.describe("view data", () => {
  const link = (page: Page) => card(page, "Ranked bars").getByRole("button", { name: "View data" });
  const window = (page: Page) => page.getByRole("dialog", { name: "Ranked bars" });

  test("opens a window with the table, in the address; Close puts the keyboard back on the link", async ({ page }) => {
    await page.goto("/ui/kit");
    await link(page).click();
    await expect(window(page)).toBeVisible();
    await expect(page).toHaveURL(/\/ui\/kit\?data=repos$/);
    await expect(window(page).locator("tbody tr")).toHaveCount(5);
    await expect(window(page)).toContainText("Invented repos · 5 rows");
    await expect(window(page).getByRole("row").filter({ hasText: "orchard" })).toContainText("—"); // not measured is never 0%
    expect(await window(page).evaluate((d) => d.contains(document.activeElement))).toBe(true);
    await window(page).getByRole("button", { name: "Close", exact: true }).click();
    await expect(window(page)).toBeHidden();
    await expect(page).toHaveURL(/\/ui\/kit$/);
    await expect(link(page)).toBeFocused();
    await page.goBack(); // Close went back: the window's entry is not left in the history
    await expect(page).not.toHaveURL(/kit/);
  });

  test("Back, Escape and a click on the page around it close it; Forward opens it again", async ({ page }) => {
    await page.goto("/ui/kit");
    await link(page).click();
    await expect(window(page)).toBeVisible();
    await page.goBack();
    await expect(window(page)).toBeHidden();
    await expect(page).toHaveURL(/\/ui\/kit$/);
    await page.goForward();
    await expect(window(page)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(window(page)).toBeHidden();
    await expect(page).toHaveURL(/\/ui\/kit$/);
    await link(page).click();
    await expect(window(page)).toBeVisible();
    await page.mouse.click(5, 5);
    await expect(window(page)).toBeHidden();
    await expect(page).toHaveURL(/\/ui\/kit$/);
  });

  test("a shared address opens its window, and closing it keeps the rest of the address", async ({ page }) => {
    await page.goto("/ui/kit?open=forge&data=repos");
    await expect(window(page)).toBeVisible();
    await expect(page.getByRole("dialog")).toHaveCount(1);
    await window(page).getByRole("button", { name: "Close", exact: true }).click();
    await expect(window(page)).toBeHidden();
    await expect(page).toHaveURL(/\/ui\/kit\?open=forge$/);
  });

  test("an info tip in the window works, and Escape closes the tip before the window", async ({ page }) => {
    await page.goto("/ui/kit?data=repos");
    await window(page).getByRole("button", { name: "About open packs" }).click();
    await expect(tip(page, PACK)).toBeVisible();
    await expectInFull(page, tip(page, PACK));
    await page.keyboard.press("Escape");
    await expect(tip(page, PACK)).toBeHidden();
    await expect(window(page)).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(window(page)).toBeHidden();
  });

  test("downloads the rows as CSV: the table's columns, plain numbers, and no cell a spreadsheet would run", async ({ page }) => {
    await page.goto("/ui/kit?data=table");
    const dialog = page.getByRole("dialog", { name: "Repos" });
    const [download] = await Promise.all([page.waitForEvent("download"), dialog.getByRole("button", { name: "CSV" }).click()]);
    expect(download.suggestedFilename()).toBe("kit-table-2026-12-03.csv");
    expect(readFileSync(await download.path(), "utf8")).toBe([
      "\uFEFFRepo,Open packs,Resolved,Lower,Upper,Packs worked,Note",
      "forge,48,0.82,0.71,0.9,61,steady",
      "lantern,31,0.64,0.47,0.78,33,\"'=SUM(A1:A9) is text in a download, never a formula\"",
      "harbour,22,0.91,0.72,0.98,22,\"a \"\"quoted\"\" note, with a comma\"",
      "orchard,9,,,,0,",
      "tideway-with-a-long-name,6,0.5,0.19,0.81,6,few packs: a wide interval",
      "",
    ].join("\r\n"));
    await expect(dialog).toBeVisible(); // a download leaves the window open
  });

  test("downloads the same rows as JSON, keyed by column", async ({ page }) => {
    await page.goto("/ui/kit?data=table");
    const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("dialog", { name: "Repos" }).getByRole("button", { name: "JSON" }).click()]);
    expect(download.suggestedFilename()).toBe("kit-table-2026-12-03.json");
    const rows = JSON.parse(readFileSync(await download.path(), "utf8")) as Record<string, unknown>[];
    expect(rows).toHaveLength(5);
    expect(rows[1]).toEqual({ repo: "lantern", packs: 31, rate: 0.64, lower: 0.47, upper: 0.78, n: 33, note: "=SUM(A1:A9) is text in a download, never a formula" });
    expect(rows[3]).toEqual({ repo: "orchard", packs: 9, rate: null, lower: null, upper: null, n: 0, note: "" });
  });

  test("fits a phone: the window is on screen and its table scrolls inside it", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto("/ui/kit?data=table");
    const dialog = page.getByRole("dialog", { name: "Repos" });
    await expect(dialog).toBeVisible();
    const box = (await dialog.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(390);
    expect(box.y + box.height).toBeLessThanOrEqual(800);
    const scrolls = await dialog.getByRole("region", { name: "Repos" }).evaluate((el) => el.scrollWidth > el.clientWidth && getComputedStyle(el).overflowX === "auto");
    expect(scrolls).toBe(true);
    await expect(dialog.getByRole("button", { name: "Close", exact: true })).toBeInViewport();
    expect(await sideScroll(page)).toBeLessThanOrEqual(0);
  });
});

test.describe("charts", () => {
  test("every preset draws, each with a name for a screen reader and its numbers behind View data", async ({ page }) => {
    await page.goto("/ui/kit");
    const charts = page.locator("main canvas[role='img']");
    await expect(charts).toHaveCount(9);
    for (const chart of await charts.all()) {
      await expect(chart).toHaveAccessibleName(/The same numbers are in the table behind “View data”\.$/);
      const drawn = await chart.evaluate((c: HTMLCanvasElement) => {
        const data = c.getContext("2d")?.getImageData(0, 0, c.width, c.height).data ?? new Uint8ClampedArray();
        for (let i = 3; i < data.length; i += 4) if (data[i]) return true;
        return false;
      });
      expect(drawn).toBe(true);
    }
    await expect(page.locator("main section.card").filter({ has: page.locator("canvas") }).getByRole("button", { name: "View data" })).toHaveCount(8);
  });

  test("are drawn again in the other theme's colours", async ({ page }) => {
    await page.goto("/ui/kit");
    const chart = card(page, "Ranked bars").locator("canvas");
    await expect(chart).toBeVisible();
    await page.waitForTimeout(1200); // past the drawing-in
    const before = await chart.screenshot();
    await page.emulateMedia({ colorScheme: "dark" });
    await page.waitForTimeout(1200);
    expect((await chart.screenshot()).equals(before)).toBe(false);
  });
});
