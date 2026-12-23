import type { Page } from "@playwright/test";
import { expect, fixture, rows, test } from "./mock";

const card = (page: Page, title: string) => page.locator("section.card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });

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
  const panel = page.getByRole("region", { name: "Run", exact: true });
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

test("the panel steps through the rows as the table has them sorted, and the sort stays when the rows are read again", async ({ page }) => {
  await page.goto("/ui/runs?status=failed");
  const started = page.locator("thead th").filter({ has: page.getByRole("button", { name: "Started", exact: true }) });
  const first = await rows(page).first().getByRole("link").getAttribute("data-row");
  await started.getByRole("button", { name: "Started", exact: true }).click(); // words: A to Z, so the oldest run first
  await expect(started).toHaveAttribute("aria-sort", "ascending");
  await expect(rows(page).last().getByRole("link")).toHaveAttribute("data-row", first ?? "");
  await rows(page).first().getByRole("link").click();
  const panel = page.getByRole("region", { name: "Run", exact: true });
  await expect(panel).toContainText("1 of 8");
  await page.keyboard.press("j");
  await expect(panel).toContainText("2 of 8");
  await expect(rows(page).nth(1)).toHaveAttribute("data-open", "true"); // the row under it on screen, not the next one read
  await page.keyboard.press("Escape");
  await page.getByLabel("Status").selectOption(""); // another read: the table leaves the page and comes back
  await expect(rows(page)).toHaveCount(60);
  await expect(started).toHaveAttribute("aria-sort", "ascending");
});

test("keys pressed faster than the page draws each count", async ({ page }) => {
  await page.goto("/ui/runs?status=failed");
  await rows(page).first().getByRole("link").click();
  const panel = page.getByRole("region", { name: "Run", exact: true });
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
  await expect(page.getByRole("region", { name: "Run", exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("region", { name: "Run", exact: true })).toBeHidden();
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
  await expect(page.getByRole("region", { name: "Run", exact: true })).toContainText("2 of 60");
});

test("a failed read says so", async ({ page, api }) => {
  api.answer("/audit/runs.json", { status: 500, json: { detail: "database is down" } });
  await page.goto("/ui/runs");
  await expect(page.getByRole("alert").filter({ hasText: "database is down" })).toBeVisible();
});

test("the loaded runs are drawn over time, failed ones marked, and the charts say they show only this page", async ({ page, api }) => {
  await page.goto("/ui/runs");
  const findings = card(page, "Findings per run");
  await expect(findings.getByRole("img", { name: /^Findings stored per run over time, one line per pipeline; 8 failed runs are marked with a cross/ })).toBeVisible();
  await expect(findings).toContainText("All 60 runs that match");
  await expect(findings).toContainText("failed run (8)");
  await expect(card(page, "Duration").getByRole("img", { name: /^Duration per run over time/ })).toBeVisible();
  await findings.getByRole("button", { name: "View data" }).click();
  const window = page.getByRole("dialog", { name: "Findings per run" });
  await expect(window.locator("tbody tr")).toHaveCount(60);
  await expect(window.getByRole("row").filter({ hasText: "repo-audit-0001" })).toContainText("12m 0s");
  await page.keyboard.press("Escape");
  await expect(rows(page)).toHaveCount(60); // the list stays: it is how a run opens
  // a longer list than the page holds: the charts say they show a part
  api.answer("/audit/runs.json", { json: { ...fixture<object>("runs/runs.json"), total: 240 } });
  await page.reload();
  await expect(findings).toContainText("Only the 60 runs loaded on this page, of 240");
});

test("the charts follow the filter, and a list with no runs draws none", async ({ page, api }) => {
  await page.goto("/ui/runs?status=failed");
  await expect(card(page, "Findings per run")).toContainText("All 8 runs that match");
  api.answer("/audit/runs.json", { json: { ...fixture<object>("runs/runs.json"), runs: [], total: 0 } });
  await page.reload();
  await expect(page.getByText("No runs match these filters.")).toBeVisible();
  await expect(card(page, "Findings per run")).toHaveCount(0);
});

test("the list's headings explain their words", async ({ page }) => {
  await page.goto("/ui/runs");
  await page.getByRole("columnheader", { name: /^Pipeline/ }).getByRole("button", { name: "About pipeline" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: /^The kind of audit a run is/ })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("columnheader", { name: /^Findings/ }).getByRole("button", { name: "About findings" }).focus();
  await expect(page.getByRole("tooltip").filter({ hasText: /^Findings saved in the database under this run/ })).toBeVisible();
});

test("a run shows its severities with the change, its repos as bars and where its time went", async ({ page }) => {
  await page.goto("/ui/runs/repo-audit-0001");
  const severity = card(page, "Findings by severity");
  await expect(severity.getByRole("img", { name: "Critical 1, High 2, Medium 4, Low 5, Info 0" })).toBeVisible();
  await expect(severity.locator(".legend")).toContainText("Critical 1+1");
  await expect(severity.locator(".legend")).toContainText("Medium 4−1");
  await severity.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog", { name: "Findings by severity" }).locator("tbody tr")).toHaveCount(5);
  await page.keyboard.press("Escape");
  const repos = card(page, "Per-repo results");
  await expect(repos.getByRole("img", { name: /^Findings per repo, stacked by severity/ })).toBeVisible();
  await expect(repos).toContainText("harbour failed after 3 attempts scanner timed out"); // what went wrong stays on the page
  await repos.getByRole("button", { name: "View data" }).click();
  const window = page.getByRole("dialog", { name: "Per-repo results" });
  await expect(window.getByRole("row").filter({ hasText: "forge" })).toContainText("9");
  await expect(window.getByRole("link", { name: "forge" })).toHaveAttribute("href", /run_id=repo-audit-0001&repo=forge/);
  await page.keyboard.press("Escape");
  const stages = card(page, "Where the time went");
  await expect(stages.locator(".legend")).toContainText("llm review 7m 30s");
  await stages.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog", { name: "Stages" }).locator("tbody tr")).toHaveCount(3);
});

for (const path of ["/ui/runs", "/ui/runs/repo-audit-0001"]) {
  test(`${path} fits a phone`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.locator(".card").first()).toBeVisible();
    await expect(page.getByText("Loading…")).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}
