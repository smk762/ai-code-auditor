// A pack's own page (the list is Work's: work.spec.ts).
import { expect, fixture, test } from "./mock";

const saved = (id: string, status: string) => ({
  json: { id, status, status_note: "", status_updated_at: "2026-01-10T06:00:00+00:00", draft_pr_url: null, attribution: { agent: "" } },
});

test("the page saves a status, and an override only with a reason", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0001/status", saved("pack-forge-0001", "resolved"));
  await page.goto("/ui/packs/pack-forge-0001");
  const save = page.getByRole("button", { name: "Save status" });
  await page.getByLabel("Status", { exact: true }).selectOption("resolved");
  await page.getByLabel("Note").fill("too short");
  await save.click();
  await expect(page.getByText("at least 20 characters), or resolve it through")).toBeVisible();
  expect(api.sent).toEqual([]);
  await page.getByLabel("Note").fill("  Fixed by hand in the last release.  ");
  await save.click();
  await expect(page.getByText("Saved: resolved")).toBeVisible();
  expect(api.sent).toEqual([{ status: "resolved", note: "", force: false, take_reserved: false, take_past_cap: false, fixes_dev: false, override_reason: "Fixed by hand in the last release." }]);
});

test("one save at a time", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0002/status", saved("pack-forge-0002", "open"));
  let release = () => {};
  const held = new Promise<void>((r) => { release = r; });
  await page.route("**/pack-forge-0002/status", async (route) => { await held; await route.fallback(); });
  await page.goto("/ui/packs/pack-forge-0002");
  await page.getByRole("button", { name: "Save status" }).click();
  await expect(page.getByRole("button", { name: "Saving…" })).toBeDisabled();
  release();
  await expect(page.getByText("Saved: open")).toBeVisible();
  expect(api.sent).toHaveLength(1);
});

test("a pack leads to its finding, PRs, run, repo, class and wiki", async ({ page }) => {
  await page.goto("/ui/packs/pack-forge-0001");
  const main = page.getByRole("main");
  await expect(page).toHaveTitle(/^File handle kept open/);
  await expect(main.getByRole("link", { name: "as run repo-audit-0001 reported it" })).toHaveAttribute("href", "/ui/findings/101");
  await expect(main.getByRole("link", { name: "Draft PR" })).toHaveAttribute("href", "https://github.com/example/forge/pull/7");
  await expect(main.getByRole("link", { name: "forge #5" })).toHaveAttribute("href", "https://github.com/example/forge/pull/5");
  await expect(main.getByRole("link", { name: "repo-audit-0001", exact: true })).toHaveAttribute("href", "/ui/runs/repo-audit-0001");
  await expect(main.getByRole("link", { name: "forge", exact: true })).toHaveAttribute("href", "/ui/repos/forge");
  await expect(main.getByRole("link", { name: "pack-class-resource-leak" })).toHaveAttribute("href", "/ui/packs/pack-class-resource-leak");
  await expect(main.getByRole("link", { name: "Architecture" })).toHaveAttribute("href", "/ui/wiki/forge/architecture");
  await expect(main.getByText("The queue never drains in a unit test.")).toBeVisible();
  await main.getByText("Similar past findings (2)").click();
  await expect(main.getByRole("link", { name: "Socket left open after a timeout" })).toBeVisible();
});

test("the status history is a timeline with its table behind a link, and the page explains its words", async ({ page }) => {
  await page.goto("/ui/packs/pack-forge-0001");
  const steps = page.getByRole("list", { name: "Status history" }).getByRole("listitem");
  await expect(steps).toHaveCount(2);
  await expect(steps.first()).toContainText("released: needs a fixture"); // the newest first
  await page.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog").getByRole("row").filter({ hasText: "taken by the loop" })).toContainText("example-agent");
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "About score" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "A pack's priority number" })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "About model-given classes" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "which no person has checked" })).toBeVisible();
  await page.goto("/ui/packs/pack-class-resource-leak");
  await page.getByRole("button", { name: "About proven" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "stays quiet on a good one" })).toBeVisible();
});

test("a stored address that isn't https is text, never a link", async ({ page }) => {
  await page.goto("/ui/packs/pack-harbour-0004");
  await expect(page.getByText("Draft PR")).toBeVisible();
  await expect(page.getByRole("link", { name: "Draft PR" })).toHaveCount(0);
});

test("a class pack shows its guards and the findings it stands for", async ({ page }) => {
  await page.goto("/ui/packs/pack-class-resource-leak");
  await expect(page.getByText("Guard for resource leak (lint)")).toBeVisible();
  await expect(page.getByText("fires on the seeded example")).toBeVisible();
  await expect(page.getByText("Findings: 2 open of 3")).toBeVisible();
  await expect(page.getByText("guard can't express it")).toBeVisible();
});

test("what agents reported is on the pack's page", async ({ page }) => {
  await page.goto("/ui/packs/pack-forge-0001");
  await expect(page.getByText("Agent feedback")).toBeVisible();
});

test("the pack stands when the similar packs can't be read, and an unknown pack says so", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0001/similar", { status: 500, json: { detail: "no database" } });
  await page.goto("/ui/packs/pack-forge-0001");
  await expect(page.getByRole("heading", { name: "Recommendation" })).toBeVisible();
  await expect(page.getByText("Similar past findings")).toBeHidden();
  await page.goto("/ui/packs/pack-nope");
  await expect(page.getByRole("alert").filter({ hasText: "404" })).toBeVisible();
});

test("an open pack is handed to an agent from its page", async ({ page, api }) => {
  api.answer("/audit/work/handoff", { json: fixture("packs/handoff.json") });
  await page.goto("/ui/packs/pack-forge-0001");
  await page.getByRole("button", { name: "Copy agent instruction" }).click();
  await expect(page.getByLabel("Agent instruction")).toHaveValue(/audit\/work\/handoff/);
  expect(api.calls.some((c) => c.includes("/audit/work/handoff?ids=pack-forge-0001"))).toBe(true);
});

for (const path of ["/ui/packs/pack-forge-0001", "/ui/work?repo=forge&open=pack-forge-0000"]) {
  test(`${path} fits a phone`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.locator(".card").first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}
