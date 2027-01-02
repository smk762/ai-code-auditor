import { expect, test } from "./mock";

test.describe("the menu", () => {
  test("marks the page and its group, and folds to icons until widened again", async ({ page }) => {
    await page.goto("/ui/runs");
    const menu = page.getByRole("navigation", { name: "Main" });
    await expect(menu.getByRole("link", { name: "Runs" })).toHaveAttribute("aria-current", "page");
    await expect(menu.locator("section[data-here]")).toContainText("Operations");
    await menu.getByRole("button", { name: "Fold menu" }).click();
    await expect.poll(async () => (await menu.boundingBox())?.width).toBeLessThan(60);
    await page.reload();
    await expect.poll(async () => (await menu.boundingBox())?.width).toBeLessThan(60);
    await menu.getByTitle("Widen the menu").click();
    await expect.poll(async () => (await menu.boundingBox())?.width).toBeGreaterThan(200);
  });

  test("opens a sub-menu without leaving the page, and remembers a folded group", async ({ page }) => {
    await page.goto("/ui/runs");
    const menu = page.getByRole("navigation", { name: "Main" });
    await expect(menu.getByRole("link", { name: "Gold set" })).toBeHidden();
    await menu.getByRole("button", { name: "Open the Classes sub-menu" }).click();
    await expect(menu.getByRole("link", { name: "Gold set" })).toBeVisible();
    await menu.getByRole("button", { name: "Spend" }).click();
    await expect(menu.getByRole("link", { name: "Cost efficiency" })).toBeHidden();
    await page.reload();
    await expect(menu.getByRole("link", { name: "Runs" })).toBeVisible();
    await expect(menu.getByRole("link", { name: "Cost efficiency" })).toBeHidden();
  });

  test("keeps the current page in view inside a folded group", async ({ page }) => {
    await page.goto("/ui/runs");
    const menu = page.getByRole("navigation", { name: "Main" });
    await menu.getByRole("button", { name: "Operations" }).click();
    await expect(menu.getByRole("link", { name: "Runs" })).toBeVisible();
    await expect(menu.getByRole("link", { name: "Timers" })).toBeHidden();
  });

  test("shows a folded group's icons in the strip, which has no heading to unfold it", async ({ page }) => {
    await page.goto("/ui/runs");
    const menu = page.getByRole("navigation", { name: "Main" });
    await menu.getByRole("button", { name: "Spend" }).click();
    await expect(menu.getByTitle("Cost efficiency")).toBeHidden();
    await menu.getByRole("button", { name: "Fold menu" }).click();
    await expect(menu.getByTitle("Cost efficiency")).toBeVisible();
  });

  test("is a drawer on a narrow screen", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto("/ui/runs");
    const link = page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Work" });
    await expect(link).toBeHidden();
    await page.getByRole("button", { name: "Open the menu" }).click();
    await expect(link).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(link).toBeHidden();
    const wide = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    expect(wide).toBeLessThanOrEqual(0);
  });
});

test("the theme is kept and set before the page draws", async ({ page }) => {
  await page.goto("/ui/runs");
  await page.getByRole("button", { name: /^Theme:/ }).click();
  await page.getByRole("button", { name: /^Theme:/ }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await page.reload({ waitUntil: "commit" });
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
});

test("a theme or menu width chosen in another tab applies here too", async ({ page, context }) => {
  await page.goto("/ui/runs");
  const other = await context.newPage();
  await other.goto("/ui/nothing-here"); // same origin; no API call, so no mock
  await other.evaluate(() => { localStorage.setItem("ai-audit-theme", "dark"); localStorage.setItem("ai-audit-sidebar", "rail"); });
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.locator("html")).toHaveAttribute("data-sidebar", "rail");
});

test("an unknown address is a 404 that still has the menu", async ({ page }) => {
  const r = await page.goto("/ui/nothing-here");
  expect(r?.status()).toBe(404);
  await expect(page.getByRole("heading", { name: "No such page" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
});

test("the current entry is in view in a long menu and a long row of tabs", async ({ page }) => {
  await page.setViewportSize({ width: 1200, height: 420 });
  await page.goto("/ui/architecture/patterns");
  const menu = page.getByRole("navigation", { name: "Main" });
  await expect(menu.getByRole("link", { name: "Patterns" })).toBeInViewport();
  await page.setViewportSize({ width: 390, height: 800 });
  await page.goto("/ui/trust/comparisons");
  await expect(page.getByRole("navigation", { name: "Trust" }).getByRole("link", { name: "Comparisons" })).toBeInViewport();
});

test("in the strip of icons the section's icon is in view on a sub-menu's page", async ({ page }) => {
  await page.setViewportSize({ width: 1200, height: 420 });
  await page.addInitScript(() => localStorage.setItem("ai-audit-sidebar", "rail"));
  await page.goto("/ui/architecture/patterns");
  await expect(page.getByRole("navigation", { name: "Main" }).getByTitle("Architecture")).toBeInViewport();
});

test("an old address leads to its page with its query, and an unknown one to the app's own 404", async ({ page }) => {
  await page.goto("/audit/prs?repo=forge");
  await expect(page).toHaveURL(/\/ui\/prs\?repo=forge$/);
  await page.goto("/ui/not-a-page");
  await expect(page.getByRole("heading", { name: "No such page" })).toBeVisible();
});

test("every page names the app's icon, and the icon is served as an image", async ({ page }) => {
  await page.goto("/ui/runs");
  const href = await page.locator('link[rel="icon"]').getAttribute("href");
  const icon = await page.request.get(href ?? "");
  expect(icon.status()).toBe(200);
  expect(icon.headers()["content-type"]).toContain("image/svg+xml");
});
