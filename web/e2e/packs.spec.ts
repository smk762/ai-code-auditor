import { expect, fixture, rows, test } from "./mock";

const panelOf = (page: import("@playwright/test").Page) => page.getByRole("region", { name: "Pack", exact: true });
const saved = (id: string, status: string) => ({
  json: { id, status, status_note: "", status_updated_at: "2026-01-10T06:00:00+00:00", draft_pr_url: null, attribution: { agent: "" } },
});

test("open an item, step to the next, and return to the same filters and place", async ({ page }) => {
  await page.goto("/ui/packs");
  await expect(rows(page)).toHaveCount(60);
  await page.getByLabel("Severity").selectOption("HIGH");
  await expect(page).toHaveURL(/\?severity=HIGH$/);
  await expect(rows(page)).toHaveCount(12);
  await rows(page).first().locator("[data-row]").click();
  const panel = panelOf(page);
  await expect(panel).toContainText("1 of 12");
  await expect(panel.getByText("none fails on dev without the fix")).toBeVisible();
  await page.keyboard.press("j");
  await expect(panel).toContainText("2 of 12");
  await page.keyboard.press("Escape");
  await expect(panel).toBeHidden();
  await expect(rows(page).nth(1).locator("[data-row]")).toBeFocused();
  await rows(page).first().locator("[data-row]").click();
  await panel.getByRole("link", { name: "Full page" }).click();
  await expect(page).toHaveURL(/\/ui\/packs\/pack-forge-0003$/);
  await expect(page.getByText("1 of 12")).toBeVisible();
  await page.keyboard.press("j");
  await expect(page).toHaveURL(/\/ui\/packs\/pack-harbour-0004$/);
  await expect(page.getByText("2 of 12")).toBeVisible();
  await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Packs" }).click();
  await expect(page).toHaveURL(/\/ui\/packs\?severity=HIGH$/);
  await expect(rows(page)).toHaveCount(12);
});

test("shows the work to do first, one status at a time, and pages through the rest", async ({ page, api }) => {
  await page.goto("/ui/packs");
  await expect(rows(page)).toHaveCount(60);
  expect(api.calls[0]).toContain("status=open%2Cclaimed%2Cin_progress%2Cunverified");
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(page).toHaveURL(/\?offset=100$/);
  await expect(rows(page)).toHaveCount(10);
  await page.getByRole("button", { name: /^resolved/ }).click();
  await expect(page).toHaveURL(/\?status=resolved$/); // a changed filter starts at the first page
  await expect(rows(page)).toHaveCount(8);
});

test("a link to the old board's columns still picks them", async ({ page, api }) => {
  await page.goto("/ui/packs?cols=open,claimed&cls=resource_leak");
  await expect(rows(page).first()).toBeVisible();
  expect(api.calls[0]).toContain("status=open%2Cclaimed");
  expect(api.calls[0]).toContain("cls=resource_leak");
  await expect(page.getByRole("button", { name: "open + claimed" })).toHaveAttribute("aria-pressed", "true");
});

test("a row's status is saved from the list; resolving goes to the form that asks why", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0001/status", saved("pack-forge-0001", "wontfix"));
  await page.goto("/ui/packs");
  const move = page.getByLabel("Move File handle kept open after an early return", { exact: true });
  await move.selectOption("wontfix");
  await expect(page.getByText("Moved pack-forge-0001 to wontfix")).toBeVisible();
  expect(api.sent).toEqual([{ status: "wontfix", note: "set from the packs list", force: false, override_reason: "" }]);
  await move.selectOption("resolved");
  await expect(panelOf(page)).toBeVisible();
  await expect(page.getByText("give a reason in the pack's status form")).toBeVisible();
  expect(api.sent).toHaveLength(1);
});

test("a refused move says why and leaves the row as it was", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0001/status", { status: 409, json: { detail: { error: "pack-forge-0001 is already claimed", status: "claimed" } } });
  await page.goto("/ui/packs");
  const move = page.getByLabel("Move File handle kept open after an early return", { exact: true });
  await move.selectOption("claimed");
  await expect(page.getByText("Not moved: 409 pack-forge-0001 is already claimed")).toBeVisible();
  await expect(move).toHaveValue("open");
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
  expect(api.sent).toEqual([{ status: "resolved", note: "", force: false, override_reason: "Fixed by hand in the last release." }]);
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

test("a pack saved in the panel stays in the list until the panel closes", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0001/status", saved("pack-forge-0001", "wontfix"));
  await page.goto("/ui/packs?open=pack-forge-0001");
  const panel = panelOf(page);
  await panel.getByLabel("Status", { exact: true }).selectOption("wontfix");
  await panel.getByRole("button", { name: "Save status" }).click();
  await expect(page.getByLabel("Move File handle kept open after an early return", { exact: true })).toHaveValue("wontfix");
  const lists = () => api.calls.filter((c) => c.includes("list.json")).length;
  expect(lists()).toBe(1);
  await panel.getByRole("button", { name: "Next (J)" }).click();
  await expect(panel).toContainText("2 of 60");
  await page.keyboard.press("Escape");
  await expect.poll(lists).toBe(2);
});

test("pressing the open tab after a save in the panel reads the list again", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0001/status", saved("pack-forge-0001", "wontfix"));
  await page.goto("/ui/packs?open=pack-forge-0001");
  const panel = panelOf(page);
  await panel.getByLabel("Status", { exact: true }).selectOption("wontfix");
  await panel.getByRole("button", { name: "Save status" }).click();
  await expect(page.getByLabel("Move File handle kept open after an early return", { exact: true })).toHaveValue("wontfix");
  await page.getByRole("button", { name: /^to do/ }).click();
  await expect(panel).toBeHidden();
  await expect.poll(() => api.calls.filter((c) => c.includes("list.json")).length).toBe(2);
});

test("a pack moved in the list is read again in the open panel", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0001/status", saved("pack-forge-0001", "claimed"));
  await page.goto("/ui/packs?open=pack-forge-0001");
  const status = panelOf(page).getByLabel("Status", { exact: true });
  await expect(status).toHaveValue("open");
  api.answer("/audit/packs/pack-forge-0001/detail.json", { json: { ...fixture<object>("packs/detail-1.json"), status: "claimed" } });
  await page.getByLabel("Move File handle kept open after an early return", { exact: true }).selectOption("claimed");
  await expect(status).toHaveValue("claimed"); // else a note saved there would put the old status back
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

test("a stored address that isn't https is text, never a link", async ({ page }) => {
  await page.goto("/ui/packs/pack-harbour-0004");
  await expect(page.getByText("Draft PR")).toBeVisible();
  await expect(page.getByRole("link", { name: "Draft PR" })).toHaveCount(0);
  await page.goto("/ui/packs");
  await expect(rows(page)).toHaveCount(60);
  await expect(page.locator('a[href^="javascript:"]')).toHaveCount(0);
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

for (const path of ["/ui/packs", "/ui/packs/pack-forge-0001", "/ui/packs?open=pack-forge-0001"]) {
  test(`${path} fits a phone`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.locator(".card").first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}
