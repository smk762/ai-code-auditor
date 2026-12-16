import type { Page } from "@playwright/test";
import { expect, test } from "./mock";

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
