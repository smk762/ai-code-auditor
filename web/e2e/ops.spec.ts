import type { Page } from "@playwright/test";
import { expect, fixture, rows, test } from "./mock";

const card = (page: Page, title: string) => page.locator("main section.card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });

test.beforeEach(({ page }) => page.clock.setFixedTime(new Date("2026-11-20T14:10:00Z")));

test.describe("night", () => {
  test("shows what went wrong and the scanner errors", async ({ page }) => {
    await page.goto("/ui/night");
    const problems = card(page, "Needs attention").getByRole("listitem");
    await expect(problems).toHaveCount(4);
    await expect(problems.nth(0)).toContainText("2 missions: m-03-harbour-bughunt, m-04-harbour-invariants");
    await expect(problems.nth(1)).toContainText("Static scan incomplete · semgrep on harbour failed two nights running");
    await expect(page.getByRole("group", { name: "Headline numbers" })).toContainText("2 scanner errors");
    await expect(card(page, "Missions").locator("tbody tr").first()).toContainText("failed");
    await expect(page.getByText("The latest night on record")).toBeHidden();
  });

  test("another night opens from the list, and Back returns", async ({ page, api }) => {
    await page.goto("/ui/night");
    await page.getByRole("link", { name: "rest-20261119-0030" }).click();
    await expect(page).toHaveURL(/\?run=rest-20261119-0030$/);
    await expect(page.getByText("Nothing: every mission completed")).toBeVisible();
    await expect(page.getByText("An earlier night.")).toBeVisible();
    expect(api.calls).toContain("GET /audit/night.json?run=rest-20261119-0030");
    await page.goBack();
    await expect(card(page, "Needs attention").getByRole("listitem")).toHaveCount(4);
  });

  test("says it is reading while the answer is on its way", async ({ page }) => {
    let release = () => {};
    const held = new Promise<void>((r) => { release = r; });
    await page.route("**/audit/night.json", async (route) => { await held; await route.fallback(); });
    await page.goto("/ui/night");
    await expect(page.getByRole("status").filter({ hasText: "This can take a few seconds" })).toBeVisible();
    release();
    await expect(page.getByText("This can take a few seconds")).toBeHidden();
    await expect(card(page, "Missions")).toBeVisible();
  });

  test("says when no session has run since", async ({ page }) => {
    await page.clock.setFixedTime(new Date("2026-11-23T09:00:00Z"));
    await page.goto("/ui/night");
    await expect(page.getByText(/The latest night on record started 3 d ago/)).toBeVisible();
  });

  test("a link that isn't https is shown as text", async ({ page, api }) => {
    const night = fixture<{ session: { top_findings: object[]; draft_prs: object[] } }>("ops/night.json");
    const bad = "javascript:alert(1)";
    night.session.top_findings = [{ severity: "HIGH", title: "Top one", repo: "forge", pr_url: bad }];
    night.session.draft_prs = night.session.draft_prs.map((p) => ({ ...p, title: "Draft one", url: bad }));
    api.answer("/audit/night.json", { json: night });
    await page.goto("/ui/night");
    for (const t of ["Top one", "Draft one"]) {
      await expect(page.getByText(t)).toBeVisible();
      await expect(page.getByRole("link", { name: t })).toHaveCount(0);
    }
  });

  test("says when there is no session yet", async ({ page, api }) => {
    api.answer("/audit/night.json", { json: { session: null, history: [] } });
    await page.goto("/ui/night");
    await expect(page.getByText("No rest sessions recorded yet")).toBeVisible();
  });
});

test.describe("timers", () => {
  test("sums up the jobs and names the next one", async ({ page }) => {
    await page.goto("/ui/timers");
    await expect(rows(page)).toHaveCount(9);
    const kpis = page.getByRole("group", { name: "Headline numbers" });
    await expect(kpis).toContainText("in 50 min");
    await expect(kpis).toContainText("merge-poll");
    await expect(kpis).toContainText("1 failed last run · 1 off, or never ran");
    await expect(rows(page).filter({ hasText: "Build the cost report" })).toContainText("not in the journal");
    await expect(page.getByText("This snapshot is from")).toBeHidden();
  });

  test("a job opens beside the list, steps with the keys, and Escape returns to its row", async ({ page }) => {
    await page.goto("/ui/timers");
    const link = rows(page).first().getByRole("link", { name: "replay" });
    await link.press("Enter");
    const panel = page.getByRole("region", { name: "Job" });
    await expect(panel).toContainText("ai-audit-replay.service");
    await expect(panel.getByRole("table").getByRole("row")).toHaveCount(6);
    await expect(page).toHaveURL(/\?open=ai-audit-replay$/);
    await page.keyboard.press("j");
    await expect(panel).toContainText("No runs in the journal in the last 7 days.");
    await page.keyboard.press("k");
    await page.keyboard.press("Escape");
    await expect(panel).toBeHidden();
    await expect(link).toBeFocused();
  });

  test("a job another one starts says which, and when", async ({ page }) => {
    await page.goto("/ui/timers");
    await expect(page.locator("main")).toContainText("when it succeeds");
  });

  test("an old link naming several jobs opens the first", async ({ page }) => {
    await page.goto("/ui/timers?open=ai-audit-rest,ai-audit-replay");
    await expect(page.getByRole("region", { name: "Job" })).toContainText("ai-audit-rest.service");
  });

  test("a job's link is followed only within this site", async ({ page }) => {
    await page.goto("/ui/timers");
    await expect(rows(page).filter({ hasText: "6 missions, 4 findings" }).getByRole("link", { name: "more" })).toHaveAttribute("href", "/ui/night");
    await expect(rows(page).filter({ hasText: "5 repos" }).getByRole("link", { name: "more" })).toHaveCount(0);
  });

  test("says when there is no snapshot, and when it is old", async ({ page, api }) => {
    await page.clock.setFixedTime(new Date("2026-11-20T19:00:00Z"));
    await page.goto("/ui/timers");
    await expect(page.getByText("This snapshot is from 4 h ago")).toBeVisible();
    api.answer("/audit/timers.json", { status: 404, json: { detail: "no snapshot" } });
    await page.reload();
    await expect(page.getByText("No snapshot yet")).toBeVisible();
  });
});

test.describe("what is down", () => {
  test("a service or job that is down is on every page, and the bar leads to what to do", async ({ page, api }) => {
    api.answer("/audit/alerts.json", { json: fixture<object>("ops/alerts-down.json") });
    await page.goto("/ui/night");
    const bar = page.locator(".alert-bar");
    await expect(bar).toContainText("Wiki and pack search (rag-chat) is down");
    await expect(bar).toContainText("and 1 more"); // the spend check isn't something that is down
    await bar.getByRole("link", { name: "What to do" }).click();
    const down = card(page, "Down or failing").locator("tbody tr");
    await expect(down).toHaveCount(3);
    await expect(down.nth(1)).toContainText("Turn its timer on");
    await expect(down.nth(1).getByRole("textbox")).toHaveValue("systemctl --user enable --now ai-audit-rest.timer"); // the command alone
    await expect(down.nth(1).getByRole("button", { name: "Copy" })).toBeVisible();
    await expect(down.nth(0).getByRole("textbox")).toHaveCount(0);
  });

  test("with nothing down there is no bar, and the card says so", async ({ page }) => {
    await page.goto("/ui/timers");
    await expect(page.getByText("Every service answers and every job is on schedule.")).toBeVisible();
    await expect(page.locator(".alert-bar")).toHaveCount(0);
  });

  test("an API that can't answer is never all clear", async ({ page, api }) => {
    api.answer("/audit/alerts.json", { status: 502, json: { detail: "bad gateway" } });
    await page.goto("/ui/timers");
    await expect(page.locator(".alert-bar")).toContainText("bad gateway");
    await expect(page.getByText("Every service answers")).toHaveCount(0);
  });
});

test.describe("standing agents", () => {
  test("shows where each job stands and its last run", async ({ page }) => {
    await page.goto("/ui/timers");
    const jobs = card(page, "Standing agents").locator("tbody tr");
    await expect(jobs).toHaveCount(3);
    await expect(jobs.nth(0)).toContainText("two checks are red");
    await expect(jobs.nth(1)).toContainText("3 failed run(s) in a row");
    await expect(jobs.nth(2)).toContainText("none yet");
  });

  test("hands over the line that fetches the job's instructions", async ({ page, api }) => {
    await page.goto("/ui/timers");
    await page.getByRole("button", { name: "Copy agent instruction for release-check" }).click();
    await expect(page.getByRole("textbox", { name: "Agent instruction" })).toHaveValue(/standing-agents\/release-check\/handoff\?format=text/);
    expect(api.calls).toContain("GET /audit/standing-agents/release-check/handoff");
    await page.getByRole("button", { name: "Copy agent instruction for log-watch" }).click(); // no fixture: a 404
    await expect(page.getByRole("alert").filter({ hasText: "Could not fetch the hand-off" })).toBeVisible();
    await expect(page.getByRole("textbox", { name: "Agent instruction" })).toHaveCount(0);
  });

  test("keeps its place below the jobs while one is open", async ({ page }) => {
    const gap = () => card(page, "Standing agents").evaluate((el) => getComputedStyle(el.closest(".grid")!).marginTop);
    await page.goto("/ui/timers");
    await expect(card(page, "Standing agents")).toBeVisible();
    const closed = await gap();
    await page.goto("/ui/timers?open=ai-audit-rest");
    await expect(page.getByRole("region", { name: "Job" })).toBeVisible();
    await expect(card(page, "Standing agents")).toBeVisible();
    expect(await gap()).toBe(closed);
  });

  test("needs no timers snapshot, says why it can't load, and is left out when there are none", async ({ page, api }) => {
    api.answer("/audit/timers.json", { status: 404, json: { detail: "no snapshot" } });
    await page.goto("/ui/timers");
    await expect(card(page, "Standing agents").locator("tbody tr")).toHaveCount(3);
    api.answer("/audit/standing-agents.json", { status: 500, json: { detail: "job: ask_first is missing" } });
    await page.reload();
    await expect(page.getByRole("alert").filter({ hasText: "ask_first is missing" })).toBeVisible();
    api.answer("/audit/standing-agents.json", { json: { agents: [] } });
    await page.reload();
    await expect(page.getByText("No snapshot yet")).toBeVisible();
    await expect(card(page, "Standing agents")).toHaveCount(0);
  });
});

for (const path of ["/ui/night", "/ui/timers"]) {
  test(`${path} fits a phone without sideways scrolling`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.locator("main table").first()).toBeAttached();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}
