import type { Page } from "@playwright/test";
import { expect, fixture, test } from "./mock";

/** Open a page and wait for its rows: a key pressed before the page's scripts run is lost. */
const open = async (page: Page, url: string) => {
  await page.goto(url);
  await expect(page.locator("tbody tr").first()).toBeVisible();
};
const box = (page: Page) => page.getByRole("combobox", { name: /^Search/ });

test("Ctrl-K, a few letters and Enter reach a run from any page, without the mouse", async ({ page }) => {
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await expect(box(page)).toBeFocused();
  await page.keyboard.type("0001");
  await expect(page.getByRole("option", { name: "Runs: repo-audit-0001" })).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/ui\/runs\/repo-audit-0001$/);
  // and the empty box now offers the way back to it
  await open(page, "/ui/runs");
  await page.keyboard.press("/");
  await expect(page.getByRole("option", { name: "Recent: repo-audit-0001" })).toBeVisible();
});

test("jump results come first, then hits by meaning that aren't listed yet", async ({ page }) => {
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("pool");
  await expect(page.getByRole("option", { name: "Wiki, by meaning: How connections are shared" })).toBeVisible();
  await expect(page.getByRole("option", { name: /Connection pool leaks a file/ })).toHaveCount(1);
  await expect(page.getByRole("option", { name: /Elsewhere/ })).toHaveCount(0);
  await page.keyboard.press("ArrowDown");
  await expect(page.getByRole("option", { name: "Packs: Connection pool leaks a file" })).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Escape");
  await expect(box(page)).toBeHidden();
});

test("with the search service down, the jump still answers and the box says so", async ({ page, api }) => {
  api.answer("/audit/search", { status: 502, json: { detail: "rag-chat unreachable" } });
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("pool");
  await expect(page.getByText("Search by meaning is unavailable")).toBeVisible();
  await expect(page.getByRole("option", { name: "Packs: Connection pool leaks a file" })).toBeVisible();
});

test("a filter is completed with Tab, and a typo offers the nearest match", async ({ page }) => {
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("pool sev");
  await expect(page.getByRole("option", { name: "severity:" })).toBeVisible();
  await page.keyboard.press("Tab");
  await expect(box(page)).toHaveValue("pool severity:");
  await box(page).fill("conection");
  await page.getByRole("button", { name: "connection", exact: true }).click();
  await expect(page.getByRole("option", { name: "Packs: Connection pool leaks a file" })).toBeVisible();
});

test("a page in the menu is found with the API down", async ({ page, api }) => {
  api.answer("/audit/jump.json", { status: 503, json: { detail: "starting" } });
  await open(page, "/ui/runs");
  await page.getByRole("button", { name: "Search" }).first().click();
  await box(page).fill("night");
  await expect(page.getByRole("option", { name: "Pages: Night" })).toBeVisible();
});

test("opening a second page keeps the first in the recent list", async ({ page }) => {
  for (const id of ["repo-audit-0001", "repo-audit-0002"]) {
    await page.goto(`/ui/runs/${id}`);
    // recorded once the page's scripts run, which is after the load goto waits for
    await expect.poll(() => page.evaluate(() => localStorage.getItem("ai-audit-recent"))).toContain(id);
  }
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await expect(page.getByRole("option", { name: /^Recent: / })).toHaveText([/repo-audit-0002/, /repo-audit-0001/]);
});

test("Enter pressed before the answer waits for it, and never opens a row of the query before", async ({ page }) => {
  let releasePool!: () => void;
  let poolRequested!: () => void;
  const poolAnswer = new Promise<void>((resolve) => { releasePool = resolve; });
  const poolRequest = new Promise<void>((resolve) => { poolRequested = resolve; });
  await page.route(/\/audit\/search(?:\?|$)/, async (route) => {
    if (new URL(route.request().url()).searchParams.get("q") === "pool") {
      poolRequested();
      await poolAnswer;
    }
    await route.fallback();
  });
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("pool");
  await poolRequest;
  await box(page).fill("0001");
  await page.keyboard.press("Enter");
  releasePool();
  await expect(page).toHaveURL(/\/ui\/runs\/repo-audit-0001$/);
});

test("the nearest match is offered although search by meaning found something", async ({ page, api }) => {
  api.answer("/audit/search", { json: fixture("search/search-pool.json") });
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("conection");
  await expect(page.getByRole("option", { name: /by meaning/ }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "connection", exact: true })).toBeVisible();
});

test("adding a repo filter asks the meaning search again, for that repo", async ({ page, api }) => {
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("pool");
  await expect(page.getByRole("option", { name: /^Wiki, by meaning/ })).toBeVisible();
  await box(page).fill("pool repo:forge");
  await expect.poll(() => api.calls.filter((c) => c.includes("/audit/search?"))).toEqual([
    "GET /audit/search?q=pool&top_k=8", "GET /audit/search?q=pool&top_k=8&repo=forge"]);
});

test("Enter on a word that could start a filter opens the page; Tab completes the filter", async ({ page, api }) => {
  api.answer("/audit/jump.json", { json: { q: "repo", items: [], complete: ["repo:"], did_you_mean: "", errors: [] } });
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("repo");
  await expect(page.getByRole("option", { name: "repo:", exact: true })).toBeVisible();
  await expect(page.getByRole("option", { name: "Pages: Repos" })).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Tab");
  await expect(box(page)).toHaveValue("repo:");
});

test("Enter on a word that could start a filter presses enter to open the page", async ({ page, api }) => {
  api.answer("/audit/jump.json", { json: { q: "repo", items: [], complete: ["repo:"], did_you_mean: "", errors: [] } });
  await open(page, "/ui/runs");
  await page.keyboard.press("Control+k");
  await box(page).fill("repo");
  await expect(page.getByRole("option", { name: "repo:", exact: true })).toBeVisible();
  await expect(page.getByRole("option", { name: "Pages: Repos" })).toHaveAttribute("aria-selected", "true");
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\/ui\/repos/);
});

test("closing the box gives the focus back", async ({ page }) => {
  await open(page, "/ui/runs");
  const opener = page.getByRole("button", { name: "Search" }).first();
  await opener.click();
  await expect(box(page)).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(opener).toBeFocused();
});
