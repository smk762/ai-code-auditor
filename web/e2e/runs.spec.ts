import { expect, rows, test } from "./mock";

test("a filter goes in the address and survives a reload", async ({ page, api }) => {
  await page.goto("/ui/runs");
  await expect(rows(page)).toHaveCount(60);
  await page.getByLabel("Status").selectOption("failed");
  await expect(page).toHaveURL(/\?status=failed$/);
  await expect(rows(page)).toHaveCount(8);
  await page.reload();
  await expect(rows(page)).toHaveCount(8);
  expect(api.calls.at(-1)).toContain("status=failed");
});

test("a row opens beside the list, steps with the keys, and Back closes it", async ({ page }) => {
  await page.goto("/ui/runs?status=failed");
  await rows(page).first().getByRole("link").click();
  const panel = page.getByRole("region", { name: "Run" });
  await expect(panel).toContainText("1 of 8");
  await expect(page).toHaveURL(/status=failed&open=/);
  await page.keyboard.press("j");
  await expect(panel).toContainText("2 of 8");
  await page.keyboard.press("k");
  await expect(panel).toContainText("1 of 8");
  await page.goBack();
  await expect(panel).toBeHidden();
  await expect(page).toHaveURL(/\?status=failed$/);
});

test("keys pressed faster than the page draws each count", async ({ page }) => {
  await page.goto("/ui/runs?status=failed");
  await rows(page).first().getByRole("link").click();
  const panel = page.getByRole("region", { name: "Run" });
  await expect(panel).toContainText("1 of 8");
  await page.evaluate(() => {
    for (const key of ["j", "j", "j", "k"]) document.body.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
  });
  await expect(panel).toContainText("3 of 8");
  await page.evaluate(() => {
    for (const key of ["j", "Escape"]) document.body.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
  });
  await expect(panel).toBeHidden();
  await expect(rows(page).nth(3).getByRole("link")).toBeFocused();
});

test("Escape closes the panel and returns the keyboard to its row", async ({ page }) => {
  await page.goto("/ui/runs");
  const link = rows(page).nth(2).getByRole("link");
  await link.click();
  await expect(page.getByRole("region", { name: "Run" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("region", { name: "Run" })).toBeHidden();
  await expect(link).toBeFocused();
});

test("a run's own page steps through the list and leads back to it as it was", async ({ page }) => {
  await page.goto("/ui/runs");
  await expect(rows(page)).toHaveCount(60);
  await page.evaluate(() => window.scrollTo(0, 900));
  await page.waitForTimeout(100);
  await rows(page).nth(0).getByRole("link").evaluate((a: HTMLAnchorElement) => { location.href = a.href; });
  await expect(page).toHaveURL(/\/ui\/runs\/repo-audit-0001$/);
  await expect(page.getByRole("heading", { name: /repo-audit repo-audit-0001/ })).toBeVisible();
  await expect(page.getByText("File handle kept open after an early return")).toBeVisible();
  await expect(page.getByText("1 of 60")).toBeVisible();
  await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Runs" }).click();
  await expect(rows(page)).toHaveCount(60);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(900);
});

test("the way back keeps the filters last chosen, when two of them show the same rows", async ({ page }) => {
  await page.goto("/ui/runs");
  await expect(rows(page)).toHaveCount(60);
  await page.getByLabel("Show").selectOption("200");
  await expect(page).toHaveURL(/limit=200$/);
  await expect(rows(page)).toHaveCount(60);
  await page.getByLabel("Show").selectOption("100");
  await expect(page).toHaveURL(/\/ui\/runs$/);
  await page.goto("/ui/runs/repo-audit-0001");
  const back = page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Runs" });
  await expect(back).toHaveAttribute("href", "/ui/runs");
});

test("a click anywhere in a row opens it", async ({ page }) => {
  await page.goto("/ui/runs");
  await rows(page).nth(1).locator("td").first().click();
  await expect(page.getByRole("region", { name: "Run" })).toContainText("2 of 60");
});

test("a failed read says so", async ({ page, api }) => {
  api.answer("/audit/runs.json", { status: 500, json: { detail: "database is down" } });
  await page.goto("/ui/runs");
  await expect(page.getByRole("alert").filter({ hasText: "database is down" })).toBeVisible();
});
