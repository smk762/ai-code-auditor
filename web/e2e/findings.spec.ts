import { expect, fixture, rows, test } from "./mock";

type List = { findings: { id: number; title: string }[]; run: unknown; packs: { open_total: number; open_ids: string[] } };
const panelOf = (page: import("@playwright/test").Page) => page.getByRole("region", { name: "Finding", exact: true });
const pick = (page: import("@playwright/test").Page, name: string) => page.getByRole("combobox", { name });

test("open an item, step to the next, and return to the same filters and place", async ({ page }) => {
  await page.goto("/ui/findings");
  await expect(rows(page)).toHaveCount(60);
  await pick(page, "Severity").selectOption("HIGH");
  await expect(page).toHaveURL(/\?severity=HIGH$/);
  await expect(rows(page)).toHaveCount(12);
  await rows(page).first().locator("[data-row]").click();
  const panel = panelOf(page);
  await expect(panel).toContainText("1 of 12");
  await expect(panel.getByRole("heading", { name: "Retry loop never gives up when the queue is empty" })).toBeVisible();
  await page.keyboard.press("j");
  await expect(panel).toContainText("2 of 12");
  await page.keyboard.press("k");
  await panel.getByRole("link", { name: "Full page" }).click();
  await expect(page).toHaveURL(/\/ui\/findings\/103$/);
  await expect(page.getByText("1 of 12")).toBeVisible();
  await expect(page).toHaveTitle(/^Retry loop never gives up/);
  await page.keyboard.press("j");
  await expect(page).toHaveURL(/\/ui\/findings\/104$/);
  await expect(page.getByText("2 of 12")).toBeVisible();
  await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Findings" }).click();
  await expect(page).toHaveURL(/\/ui\/findings\?severity=HIGH$/);
  await expect(rows(page)).toHaveCount(12);
});

test("the list comes back at the scroll position it was left at", async ({ page }) => {
  await page.goto("/ui/findings");
  await expect(rows(page)).toHaveCount(60);
  await page.evaluate(() => window.scrollTo(0, 700));
  await page.waitForTimeout(100);
  await rows(page).first().locator("[data-row]").evaluate((a: HTMLAnchorElement) => { location.href = a.href; });
  await expect(page.getByText("1 of 60")).toBeVisible();
  await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Findings" }).click();
  await expect(rows(page)).toHaveCount(60);
  await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(700);
});

test("every parameter other pages link with reaches the API", async ({ page, api }) => {
  const query = "run_id=repo-audit-0001&repo=forge&severity=critical%2Chigh&source=llm&type=bug&q=queue&change=new&pack_status=open";
  await page.goto(`/ui/findings?${query}`);
  await expect(rows(page).first()).toBeVisible();
  const asked = new URL(api.calls.find((c) => c.includes("/findings/list.json"))?.slice(4) ?? "", "http://x").searchParams;
  expect(Object.fromEntries(asked)).toMatchObject({
    run_id: "repo-audit-0001", repo: "forge", severity: "CRITICAL,HIGH", source: "llm", type: "bug", q: "queue", change: "new", pack_status: "open",
  });
  await expect(pick(page, "Severity")).toHaveValue("CRITICAL,HIGH");
  await expect(page.getByRole("button", { name: "New", exact: true })).toHaveAttribute("aria-pressed", "true");
  await expect(page.getByLabel("Search title or file")).toHaveValue("queue");
});

test("a number in the matrix filters the list, and again clears it", async ({ page }) => {
  await page.goto("/ui/findings");
  const cell = page.getByRole("button", { name: /^forge, high:/ });
  await cell.click();
  await expect(page).toHaveURL(/\?repo=forge&severity=HIGH$/);
  await expect(cell).toHaveAttribute("aria-pressed", "true");
  await cell.click();
  await expect(page).toHaveURL(/\/ui\/findings$/);
});

test("fixed findings are listed from the run before", async ({ page }) => {
  await page.goto("/ui/findings?change=fixed");
  await expect(rows(page)).toHaveCount(4);
  await expect(page.getByText("4 findings fixed since the previous run match")).toBeVisible();
});

test("the open packs the filters match are handed over, and a changed filter takes the instruction away", async ({ page, api }) => {
  api.answer("/audit/work/handoff", { json: fixture("packs/handoff.json") });
  const { packs } = fixture<List>("findings/list-high.json");
  await page.goto("/ui/findings?severity=HIGH");
  await page.getByRole("button", { name: `Copy agent instruction (${packs.open_total} open packs · high)` }).click();
  await expect(page.getByRole("textbox", { name: "Agent instruction" })).toHaveValue(/audit\/work\/handoff/);
  const asked = new URL(api.calls.find((c) => c.includes("/work/handoff"))?.slice(4) ?? "", "http://x");
  expect(asked.searchParams.get("ids")).toBe(packs.open_ids.join(","));
  await pick(page, "Severity").selectOption("");
  await expect(page.getByRole("textbox", { name: "Agent instruction" })).toBeHidden();
});

test("one batch narrows to a repo and severity with open packs", async ({ page }) => {
  await page.goto("/ui/findings");
  await expect(rows(page)).toHaveCount(60);
  await expect(page).toHaveURL(/\/ui\/findings$/); // a plain visit is never filtered by itself
  await page.getByRole("button", { name: "Pick one batch" }).click();
  await expect(page).toHaveURL(/\?repo=\w+&severity=[A-Z]+$/);
});

test("a slow answer for filters already left never replaces the newer one", async ({ page }) => {
  await page.goto("/ui/findings");
  await expect(rows(page)).toHaveCount(60);
  let release = () => {};
  const held = new Promise<void>((r) => { release = r; });
  await page.route(/findings\/list\.json\?.*severity=HIGH/, async (route) => { await held; await route.fallback().catch(() => {}); });
  await pick(page, "Severity").selectOption("HIGH");
  await pick(page, "Severity").selectOption("");
  await page.getByRole("button", { name: "Fixed", exact: true }).click();
  await expect(rows(page)).toHaveCount(4);
  release();
  await page.waitForTimeout(200);
  await expect(rows(page)).toHaveCount(4);
});

test("a finding leads to its pack, PR, runs, repo, wiki and neighbours", async ({ page }) => {
  await page.goto("/ui/findings/102");
  const main = page.getByRole("main");
  await expect(main.getByRole("link", { name: "Reported" })).toHaveAttribute("href", "/ui/findings/2");
  await expect(main.getByText("worded as “Seconds passed where milliseconds are expected”")).toBeVisible();
  await expect(main.getByRole("link", { name: "forge", exact: true }).first()).toHaveAttribute("href", "/ui/repos/forge");
  await expect(main.getByRole("link", { name: "Architecture" })).toHaveAttribute("href", "/ui/wiki/forge/architecture");
  await expect(main.getByRole("link", { name: "repo-audit-0001" })).toHaveAttribute("href", "/ui/runs/repo-audit-0001");
  await expect(main.locator('a[href="/ui/packs/pack-forge-0002"]')).toBeVisible();
  await page.goto("/ui/findings/101");
  await expect(main.getByRole("link", { name: "Draft PR" })).toHaveAttribute("href", "https://github.com/example/forge/pull/7");
  await page.goto("/ui/findings/2");
  await expect(main.getByText("this finding has no pack")).toBeVisible();
});

test("a run that didn't review the file can't say a finding is new or gone", async ({ page, api }) => {
  const seen = (run_id: string, unreviewed: boolean) => ({ run_id, started_at: "2026-01-09T03:00:00+00:00", finding: null, unreviewed });
  const show = async (unreviewed: boolean) => {
    api.answer("/audit/findings/101/detail.json", { json: {
      ...fixture<object>("findings/detail-101.json"), previous: seen("repo-audit-0002", unreviewed), newest: seen("repo-audit-0000", unreviewed),
    } });
    await page.goto("/ui/findings/101");
  };
  const main = page.getByRole("main");
  await show(false);
  await expect(main.getByText("New here: not reported in")).toBeVisible();
  await expect(main.getByText("Gone: not reported in")).toBeVisible();
  await show(true);
  await expect(main.getByText("which didn't review all of this file")).toHaveCount(2);
  await expect(main.getByText(/New here|Gone/)).toHaveCount(0);
});

test("trends and dropped are pages, not ids, and a word is not a finding", async ({ page, api }) => {
  await page.goto("/ui/findings/trends");
  await expect(page.getByRole("heading", { name: "Findings over time" })).toBeVisible();
  await page.goto("/ui/findings/dropped");
  await expect(page.getByRole("heading", { name: "Dropped by the scan" })).toBeVisible();
  await page.goto("/ui/findings/latest");
  await expect(page.getByText("There is none called “latest”")).toBeVisible();
  expect(api.calls.filter((c) => c.includes("detail.json"))).toEqual([]);
});

test("the trend ends with the finding flow per week, and a failed read of it leaves the chart", async ({ page, api }) => {
  await page.goto("/ui/findings/trends");
  await expect(page.locator("#flow tbody tr").first().locator("td")).toHaveText(["2026-W02", "6", "11", "0", "1"]);
  api.answer("/audit/trust/activity.json", { status: 500, json: { detail: "bad file" } });
  await page.reload();
  await expect(page.getByText("Could not load this: 500 bad file")).toBeVisible();
  await expect(page.getByRole("img", { name: /Findings per run for all repos/ })).toBeVisible();
});

test("the trend narrows to a repo and its runs open the list", async ({ page }) => {
  await page.goto("/ui/findings/trends");
  await expect(page.getByRole("img", { name: /Findings per run for all repos/ })).toBeVisible();
  await expect(page.getByText("+14 from 1 repo scanned for the first time").first()).toBeVisible();
  await expect(page.getByText("partial: 3 files not reviewed")).toBeVisible();
  await pick(page, "Repo").selectOption("forge");
  await expect(page).toHaveURL(/\?repo=forge$/);
  const run = page.getByRole("row").nth(1).getByRole("link").first();
  await expect(run).toHaveAttribute("href", "/ui/findings?run_id=repo-audit-0001&repo=forge");
});

test("dropped candidates show why, and filter", async ({ page, api }) => {
  await page.goto("/ui/findings/dropped");
  await expect(page.getByRole("cell", { name: "convention rule, not a finding" })).toBeVisible();
  await page.getByLabel("Reason").selectOption("duplicate");
  await expect(page.getByRole("cell", { name: "convention rule, not a finding" })).toBeHidden();
  await page.getByText("1 shown").click();
  await expect(page.getByText("repeats f-0012")).toBeVisible();
  api.answer("/audit/dropped-findings.json", { status: 404, json: { detail: "none" } });
  await page.reload();
  await expect(page.getByText("No scan has recorded its drops yet.")).toBeVisible();
});

test("no run yet, and a failed read, each say so", async ({ page, api }) => {
  const empty = { ...fixture<List>("findings/list.json"), run: null, previous: null, delta: null, findings: [], matrix: {} };
  api.answer("/audit/findings/list.json", { json: empty });
  await page.goto("/ui/findings");
  await expect(page.getByText("No finished run has findings stored yet.")).toBeVisible();
  api.answer("/audit/findings/list.json", { status: 500, json: { detail: "database is down" } });
  await page.reload();
  await expect(page.getByRole("alert").filter({ hasText: "database is down" })).toBeVisible();
});

for (const path of ["/ui/findings", "/ui/findings/101", "/ui/findings/trends", "/ui/findings/dropped"]) {
  test(`${path} fits a phone`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.locator(".card").first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}
