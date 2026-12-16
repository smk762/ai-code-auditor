import { expect, test } from "./mock";

test.describe("the menu", () => {
  test("marks the page and its group, and folds to icons until widened again", async ({ page }) => {
    await page.goto("/ui/runs");
    const menu = page.getByRole("navigation", { name: "Main" });
    await expect(menu.getByRole("link", { name: "Runs" })).toHaveAttribute("aria-current", "page");
    await expect(menu.locator("section[data-here]")).toContainText("Review");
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
    await menu.getByRole("button", { name: "Review" }).click();
    await expect(menu.getByRole("link", { name: "Runs" })).toBeVisible();
    await expect(menu.getByRole("link", { name: "Findings" })).toBeHidden();
  });

  test("is a drawer on a narrow screen", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto("/ui/runs");
    const link = page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Packs" });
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

test("an unknown address is a 404 that still has the menu", async ({ page }) => {
  const r = await page.goto("/ui/nothing-here");
  expect(r?.status()).toBe(404);
  await expect(page.getByRole("heading", { name: "No such page" })).toBeVisible();
  await expect(page.getByRole("navigation", { name: "Main" })).toBeVisible();
});
