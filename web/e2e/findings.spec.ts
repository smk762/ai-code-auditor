import { expect, fixture, rows, test } from "./mock";

type List = { findings: { id: number; title: string }[]; run: unknown; packs: { open_total: number; open_ids: string[] } };
const panelOf = (page: import("@playwright/test").Page) => page.getByRole("region", { name: "Finding", exact: true });
/** Close the "View data" window and wait for its history step, so the next address change isn't undone by it. */
const closeData = async (page: import("@playwright/test").Page) => { await page.keyboard.press("Escape"); await expect(page).not.toHaveURL(/[?&]data=/); };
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
  // the keyboard reaches a bar's part too, and the repo's name filters to the repo alone
  await cell.focus();
  await page.keyboard.press("Enter");
  await expect(page).toHaveURL(/\?repo=forge&severity=HIGH$/);
  await page.getByRole("button", { name: "forge", exact: true }).click();
  await expect(page).toHaveURL(/\?repo=forge$/);
});

test("the run's change is a tile each, the bars' numbers are behind View data, and the packs are one bar", async ({ page }) => {
  await page.goto("/ui/findings");
  const tiles = page.getByRole("group", { name: "Change since the previous run" }).locator(".kpi");
  await expect(tiles.locator(".value")).toHaveText(["24", "4", "0", "2"]);
  await expect(tiles.first()).toContainText("14 in 1 repo scanned for the first time");
  await page.getByRole("button", { name: "About not reviewed" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "is not known to be fixed" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("img", { name: /^Findings after each of the last 10 runs, oldest first: 106, / })).toBeVisible();
  await expect(page.getByRole("img", { name: "open 24, in flight 12, unverified 6, resolved 6, wontfix 6, no pack 6" })).toBeVisible();
  await page.getByRole("columnheader", { name: "Type" }).getByRole("button", { name: "About type" }).focus();
  await expect(page.getByRole("tooltip").filter({ hasText: "What sort of problem a finding is" })).toBeVisible();
  // the bar draws claimed and in progress as one; the table keeps them apart
  await page.getByRole("region", { name: "List" }).getByRole("button", { name: "View data" }).click();
  await expect(page).toHaveURL(/\?data=packs$/);
  await expect(page.getByRole("dialog", { name: "Packs of the findings that match" }).locator("tbody tr")).toHaveText([
    "openopen24", "claimedin flight6", "in progressin flight6", "unverifiedunverified6", "resolvedresolved6", "wontfixwontfix6", "obsoleteobsolete0", "no packno pack6"]);
  await closeData(page);
  await page.getByRole("button", { name: "View data" }).first().click();
  await expect(page).toHaveURL(/\?data=matrix$/);
  const dialog = page.getByRole("dialog", { name: "Severity by repo" });
  await expect(dialog.locator("tbody tr").first().locator("td")).toHaveText(["forge", "2", "4", "5", "5", "1", "17", "±0", "no", "3"]);
  await expect(dialog.locator("tbody tr").nth(2).locator("td").nth(8)).toHaveText("yes"); // quarry: its first scan
  await closeData(page);
  await page.getByRole("button", { name: "list the fixed" }).click();
  await expect(page).toHaveURL(/\?change=fixed$/);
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
  await main.getByRole("button", { name: "About reworded" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "counts as unchanged" })).toBeVisible();
  await page.keyboard.press("Escape");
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
  const flow = page.locator("#flow");
  await expect(flow.getByRole("img", { name: /^New and gone findings per week: 2026-W01 16 new, 9 gone; 2026-W02 6 new, 12 gone/ })).toBeVisible();
  await flow.getByRole("combobox", { name: "Type" }).selectOption("security");
  await expect(flow.getByRole("img", { name: /^New and gone security findings per week: 2026-W01 2 new, 0 gone; 2026-W02 0 new, 1 gone/ })).toBeVisible();
  await flow.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog", { name: "Finding flow" }).locator("tbody tr").first().locator("td")).toHaveText(["2026-W02", "6", "11", "0", "1", "6", "12"]);
  await closeData(page);
  api.answer("/audit/trust/activity.json", { status: 500, json: { detail: "bad file" } });
  await page.reload();
  await expect(page.getByText("Could not load this: 500 bad file")).toBeVisible();
  await expect(page.getByRole("img", { name: /Findings per run for all repos/ })).toBeVisible();
});

test("the trend narrows to a repo and its runs open the list", async ({ page }) => {
  await page.goto("/ui/findings/trends");
  await expect(page.getByRole("img", { name: /Findings per run for all repos/ })).toBeVisible();
  await expect(page.getByText("+14 from 1 repo scanned for the first time").first()).toBeVisible();
  // the run reported 60: 6 are wontfix and counted nowhere here, 6 are resolved and aren't work
  await expect(page.locator(".headline").first()).toContainText("48left to do of 54 reported (6 resolved)");
  await expect(page.getByText("partial scan")).toBeVisible(); // the legend names the mark over a run that skipped files
  const runs = page.locator(".card").filter({ hasText: "Open findings" }).getByRole("button", { name: "View data" }).first();
  await runs.click();
  const dialog = page.getByRole("dialog", { name: "Run by run" });
  await expect(dialog.locator("tbody tr")).toHaveCount(10);
  await expect(dialog.locator("tbody tr").nth(3).locator("td").nth(9)).toHaveText("3"); // the run that skipped three files
  await expect(dialog.locator("tbody tr").first().locator("td")).toContainText(["10 Jan", "2", "11", "20", "18", "3", "54", "±0", "+14 from 1 repo"]);
  await closeData(page);
  await pick(page, "Repo").selectOption("forge");
  await expect(page).toHaveURL(/\?repo=forge$/);
  await expect(page.getByRole("group", { name: "Stack by" })).toHaveCount(0); // one repo has nothing to split by repo
  await runs.click();
  const run = dialog.getByRole("row").nth(1).getByRole("link").first();
  await expect(run).toHaveAttribute("href", "/ui/findings?run_id=repo-audit-0001&pack_status=in_progress%2Cclaimed%2Cunverified%2Copen%2Cresolved%2Cobsolete%2Cnone&repo=forge");
});

test("wontfix findings have a table of their own, with the reason for each", async ({ page, api }) => {
  await page.goto("/ui/findings/trends");
  const card = page.locator(".card").filter({ has: page.getByRole("heading", { name: /^Wontfix · / }) });
  const lines = card.getByRole("region", { name: "Wontfix findings" }).locator("tbody tr");
  await expect(lines).toHaveCount(6);
  await expect(lines.nth(2)).toContainText("a cancelled order never reaches this sum"); // the note says only "see feedback"
  await expect(lines.nth(5)).toContainText("no reason given");
  const long = lines.nth(1).locator("details");
  await expect(long).not.toHaveAttribute("open"); // a long reason is folded
  await long.locator("summary").click();
  await expect(long).toHaveAttribute("open");
  await expect(long).toContainText("disagree with the ledger export");
  await card.getByRole("combobox", { name: "Kind" }).selectOption("bulk");
  await expect(lines).toHaveCount(1);
  await expect(lines.first()).toContainText("closed in bulk");
  await card.getByRole("combobox", { name: "Kind" }).selectOption("");
  await pick(page, "Repo").selectOption("forge");
  await expect(lines).toHaveCount(3);
  await card.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog", { name: "Wontfix findings" }).locator("tbody tr")).toHaveCount(3);
  await closeData(page);
  api.answer("/audit/findings/wontfix.json", { status: 500, json: { detail: "bad file" } });
  await page.reload();
  await expect(page.getByText("Could not load this: 500 bad file")).toBeVisible();
  await expect(page.getByRole("img", { name: /Findings per run for/ })).toBeVisible();
});

test("the trend stacks by repo on request, with a column per repo behind it", async ({ page }) => {
  await page.goto("/ui/findings/trends");
  await page.getByRole("group", { name: "Stack by" }).getByRole("button", { name: "Repo" }).click();
  await expect(page).toHaveURL(/\?by=repo$/);
  await expect(page.getByRole("img", { name: /Findings per run for all repos, by repo/ })).toBeVisible();
  await expect(page.locator(".legend").first()).toContainText("quarry");
  await expect(page.locator(".legend").first()).not.toContainText("resolved, waiting"); // hatching is a severity's
  await page.locator(".card").filter({ hasText: "Open findings" }).getByRole("button", { name: "View data" }).first().click();
  await expect(page.getByRole("dialog").getByRole("columnheader")).toContainText(["When", "harbour", "forge", "quarry", "lantern", "Total"]);
  await closeData(page);
  await expect(page.getByRole("img", { name: "open 24, in flight 12, unverified 6, resolved 6, no pack 6" })).toBeVisible();
});

test("dropped candidates show why, and filter", async ({ page, api }) => {
  await page.goto("/ui/findings/dropped");
  await expect(page.getByRole("img", { name: "suite: 22 kept, 18 dropped of 40" })).toBeVisible();
  await page.getByRole("button", { name: "About the suite step" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "a convention rule" })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "View data" }).first().click();
  await expect(page.getByRole("dialog", { name: "What each step kept" }).locator("tbody tr").nth(2).locator("td")).toHaveText(["suite · checking suite-rule hits", "40", "22", "18"]);
  await closeData(page);
  const chart = page.getByRole("img", { name: /^Dropped candidates by reason/ });
  await expect(chart).toHaveAttribute("aria-label", /convention rule, not a finding 18, repeats another finding 4/);
  await pick(page, "Reason").selectOption("duplicate");
  await expect(chart).toHaveAttribute("aria-label", /by reason: repeats another finding 4\./);
  await expect(page.getByText("4 dropped match these filters")).toBeVisible();
  await page.getByRole("button", { name: "View data" }).nth(1).click();
  const dialog = page.getByRole("dialog", { name: "What was dropped" });
  await expect(dialog.getByRole("cell", { name: "repeats another finding" })).toBeVisible();
  await expect(dialog.getByRole("cell", { name: "convention rule, not a finding" })).toBeHidden();
  await page.getByText("1 shown").click();
  await expect(page.getByText("repeats f-0012")).toBeVisible();
  await closeData(page);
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
