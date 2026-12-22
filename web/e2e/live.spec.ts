import { expect, fixture, test } from "./mock";

test.beforeEach(({ page }) => page.clock.setFixedTime(new Date("2026-11-20T14:10:00Z")));

const card = (page: import("@playwright/test").Page, title: RegExp) => page.locator("section.card").filter({ has: page.getByRole("heading", { name: title }) });

test("shows what runs now, what is due in the next day, and what just finished", async ({ page }) => {
  await page.goto("/ui/live");
  const now = card(page, /^Running now/);
  await expect(now.getByRole("heading")).toHaveText("Running now (6)");
  const items = now.locator(".feed > li");
  await expect(items.first()).toContainText("merge-poll");
  await expect(items.nth(1)).toContainText("repo-audit-0101");
  await expect(items.nth(1)).toContainText("repo-audit · at llm_review · 1 of 4 repos");
  await expect(now.getByRole("link", { name: "Error message repeats the whole payload" })).toHaveAttribute("href", "/ui/packs/pack-forge-0009");
  await expect(items.last()).toContainText("it may have stopped without saying so"); // a day and a half "running"
  await expect(now.getByRole("link", { name: "all 15 in flight" })).toHaveAttribute("href", "/ui/work?show=in_flight");

  const next = card(page, /^Next 24 hours/);
  await expect(next.locator(".feed").first().locator("> li .what")).toHaveText(["merge-poll", "watchdog", "rest", "batch-review", "replay"]);
  await next.getByText("Standing agents (2)").click();
  await expect(next.getByText("daily at 08:30 UTC")).toBeVisible();

  const done = card(page, /^Finished in the last 24 hours/);
  await expect(done.getByRole("link", { name: "repo-audit-0100" })).toHaveAttribute("href", "/ui/runs/repo-audit-0100");
  await expect(done.getByRole("link", { name: "repo-audit-0098" })).toBeVisible();
  await expect(done.getByRole("link", { name: "repo-audit-0090" })).toHaveCount(0); // two days ago
  await expect(done.locator(".feed > li").first()).toContainText("watchdog");
});

test("a running run says how far along it is, and a job how long against its usual time", async ({ page }) => {
  await page.goto("/ui/live");
  const now = card(page, /^Running now/);
  await expect(now.locator(".feed > li").filter({ hasText: "repo-audit-0101" }).getByRole("img", { name: "1 of 4 repos done" })).toBeVisible();
  await expect(now.locator(".feed > li").filter({ hasText: "merge-poll" }).getByRole("img")).toHaveAccessibleName(/so far, longer than the usual|of the usual/);
  await expect(now.locator(".feed > li").filter({ hasText: "ecosystem-audit-0099" }).getByRole("img")).toHaveCount(0); // no repo count: nothing to draw
  await now.getByRole("button", { name: /^About running now/ }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: /^Jobs are the host's scheduled services/ })).toBeVisible();
});

test("reads again while in view, and a failed read leaves the rest", async ({ page, api }) => {
  api.answer("/audit/standing-agents.json", { status: 500, json: { detail: "registry unreadable" } });
  await page.goto("/ui/live");
  await expect(page.getByRole("alert").filter({ hasText: "registry unreadable" })).toBeVisible();
  await expect(card(page, /^Running now/).locator(".feed > li")).toHaveCount(6);
  const reads = () => api.calls.filter((c) => c.includes("/audit/timers.json")).length;
  const first = reads();
  await page.clock.runFor(16_000);
  await expect.poll(reads).toBeGreaterThan(first);
});

test("a card whose read failed says so, not that there is nothing", async ({ page, api }) => {
  api.answer("/audit/timers.json", { status: 500, json: { detail: "job list unreadable" } });
  await page.goto("/ui/live");
  await expect(card(page, /^Running now/).locator(".feed > li").first()).toBeVisible(); // runs and packs still show
  await expect(card(page, /^Next 24 hours/).getByRole("alert")).toContainText("job list unreadable");
  await expect(page.getByText("No job is due in the next day.")).toHaveCount(0);
});

test("finished runs are read by status, so runs left running can't crowd them out", async ({ page, api }) => {
  await page.goto("/ui/live");
  await expect(card(page, /^Finished in the last 24 hours/).getByRole("link", { name: "repo-audit-0100" })).toBeVisible();
  expect(api.calls.filter((c) => c.includes("/audit/runs.json") && !c.includes("status=running")))
    .toContainEqual(expect.stringContaining("status=failed%2Csuccess"));
});

test("an idle auditor says so", async ({ page, api }) => {
  const none = { ...fixture<object>("live/runs-running.json"), runs: [], total: 0 };
  api.answer("/audit/runs.json", { json: none });
  api.answer("/audit/work/queue.json", { json: { ...fixture<object>("live/in-flight.json"), rows: [], total: 0 } });
  api.answer("/audit/timers.json", { json: { ...fixture<object>("ops/timers.json"), units: [] } });
  await page.goto("/ui/live");
  await expect(page.getByText("Nothing is running.")).toBeVisible();
  await expect(page.getByText("No job is due in the next day.")).toBeVisible();
});

test("/ui/live fits a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  await page.goto("/ui/live");
  await expect(page.locator(".card").first()).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
});
