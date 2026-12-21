import { readFileSync } from "node:fs";
import type { Page } from "@playwright/test";
import { expect, fixture, test } from "./mock";

const card = (page: Page, title: string) => page.locator("main section.card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });
const row = (page: Page, title: string, text: string) => card(page, title).getByRole("row").filter({ hasText: text });

test.beforeEach(({ page }) => page.clock.setFixedTime(new Date("2026-11-20T14:10:00Z")));

const PAGES = { "/ui/usage": "budget", "/ui/usage/lanes": "lanes", "/ui/usage/models": "models", "/ui/usage/google": "google" };
for (const [path, name] of Object.entries(PAGES)) {
  test(`${path} reads only its own part of the usage data`, async ({ page, api }) => {
    await page.goto(path);
    await expect(page.locator("main .card").first()).toBeVisible();
    const own = [`/audit/usage/${name}.json`, ...(name === "budget" ? ["/audit/usage/burn.json", "/audit/usage/forecast.json"] : [])].sort();
    const read = () => [...new Set(api.calls.filter((c) => c.includes("/audit/usage")).map((c) => c.replace(/^GET |\?.*$/g, "")))].sort();
    await expect.poll(read).toEqual(own); // a page with two reads draws the first answer before it has both
    await page.waitForLoadState("networkidle");
    expect(read()).toEqual(own);
  });
}

test.describe("google", () => {
  test("shows the bill with its credits, and what the balance comes to", async ({ page }) => {
    await page.goto("/ui/usage/google");
    const kpis = page.getByRole("group", { name: "Google this budget month" });
    for (const s of ["$13.65", "$17.90", "−$4.25 credits", "$9.07", "$1.50 overdrawn"]) await expect(kpis).toContainText(s);
    await expect(row(page, "Bill by service", "Vertex AI")).toContainText("−$2.00");
    await expect(row(page, "Requests, last 24 hours", "generativelanguage")).toContainText("412");
    await expect(row(page, "Gemini tokens and limits", "PerDay")).toContainText("unknown"); // no limit read is not 0
  });

  test("never shows what was left of a window that has reset since", async ({ page }) => {
    await page.goto("/ui/usage/google");
    const quota = row(page, "Antigravity quotas", "Gemini Models");
    await expect(quota.filter({ hasText: "5 hours" })).toContainText("unknown");
    await expect(quota.filter({ hasText: "5 hours" })).not.toContainText("3%");
    await expect(quota.filter({ hasText: "weekly" })).toContainText("9%");
    await expect(quota.filter({ hasText: "weekly" })).toContainText("in 2 d");
    await expect(row(page, "Sources", "Antigravity")).toContainText("failed");
  });

  test("says live figures are old when the last read failed, and shows a Vertex balance and an unknown reset", async ({ page, api }) => {
    const g = fixture<{ sources: { id: string }[]; balances: object[]; quotas: object[] }>("spend/google.json");
    await page.goto("/ui/usage/google");
    await expect(card(page, "Requests, last 24 hours")).not.toContainText("Not up to date");
    api.answer("/audit/usage/google.json", { json: { ...g,
      sources: g.sources.map((s) => (s.id === "monitoring" ? { ...s, status: "error" } : s)),
      balances: [...g.balances, { ...g.balances[0], provider: "vertex", reading: 100, net_since: 40, left: 60 }],
      quotas: [{ group: "All Models", window: "", remaining_pct: 40, resets_at: null, read_at: "2026-11-20T14:00:00Z", stale: false }] } });
    await page.reload();
    for (const title of ["Requests, last 24 hours", "Gemini tokens and limits"]) await expect(card(page, title)).toContainText("Not up to date");
    await expect(page.getByRole("group", { name: "Google this budget month" })).toContainText("$60.00");
    await expect(row(page, "Antigravity quotas", "All Models")).toContainText("40%");
    await expect(row(page, "Antigravity quotas", "All Models")).not.toContainText("not started");
  });

  test("says nothing was read rather than $0 when no source is set up", async ({ page, api }) => {
    const g = fixture<{ sources: object[] }>("spend/google.json");
    api.answer("/audit/usage/google.json", { json: { ...g, billing: null, live: null, balances: [], quotas: [],
      sources: g.sources.map((s) => ({ ...s, status: "off", ok_at: null })) } });
    await page.goto("/ui/usage/google");
    await expect(card(page, "Bill by service")).toContainText("No bill read yet");
    await expect(row(page, "Sources", "BigQuery")).toContainText("not set up");
    await expect(page.locator("main")).not.toContainText("$0");
  });
});

test.describe("budget", () => {
  test("says what is spent, left and unknown", async ({ page }) => {
    await page.goto("/ui/usage");
    const kpis = page.getByRole("group", { name: "This budget month" });
    for (const s of ["$50.40", "56% of $90.00 cap", "$39.60", "$2.35/day", "$73.89"]) await expect(kpis).toContainText(s);
    const title = "Budget and credit left, per provider";
    await expect(row(page, title, "Google Gemini")).toContainText("$1.07 over of $8.00");
    await expect(row(page, title, "Google Gemini")).toContainText("unknown"); // no reading is never $0
    await expect(row(page, title, "xAI")).toContainText("before the 1 Dec reset");
    await expect(card(page, "Lane budgets this month")).toContainText("switched off (cap $0)");
  });

  test("a total cap of $0 is a cap, and credit that lasts years names the year", async ({ page, api }) => {
    const b = fixture<{ month: object; accounts: { id: string; run_out: object | null }[] }>("spend/budget.json");
    api.answer("/audit/usage/budget.json", { json: { ...b, month: { ...b.month, cap: 0 },
      accounts: b.accounts.map((a) => (a.id === "xai" ? { ...a, run_out: { date: "2029-03-05", days: 836, warn: false } } : a)) } });
    await page.goto("/ui/usage");
    const kpis = page.getByRole("group", { name: "This budget month" });
    await expect(kpis).toContainText("cap $0: every capped call is refused");
    await expect(kpis).not.toContainText("no total cap");
    await expect(row(page, "Budget and credit left, per provider", "xAI")).toContainText("2029");
  });

  test("records a credit reading once, then reads the budget again", async ({ page, api }) => {
    const account = fixture<{ accounts: { id: string }[] }>("spend/budget.json").accounts.find((a) => a.id === "gemini");
    await page.goto("/ui/usage");
    const form = page.getByRole("form", { name: "Record a credit reading" });
    await form.getByLabel("Provider").selectOption("gemini");
    await form.getByLabel("Balance (USD)").fill("20.5");
    await form.getByLabel("Note").fill("after top-up");
    let release = () => {};
    const held = new Promise<void>((r) => { release = r; });
    await page.route("**/audit/usage/credit", async (route) => { await held; await route.fallback(); });
    api.answer("/audit/usage/credit", { json: { ...account, credit_left: 20.5 } });
    const reads = () => api.calls.filter((c) => c.includes("budget.json")).length;
    const before = reads();
    await form.getByRole("button").click();
    await expect(form.getByRole("button")).toBeDisabled();
    await form.getByLabel("Note").press("Enter"); // a second save while the first is on its way
    release();
    await expect(form.getByRole("status")).toContainText("Recorded: Google Gemini credit, $20.50 left.");
    expect(api.sent).toEqual([{ provider: "gemini", usd: 20.5, note: "after top-up" }]);
    await expect(form.getByLabel("Balance (USD)")).toHaveValue("");
    await expect.poll(reads).toBeGreaterThan(before);
  });

  test("a refused reading says why and keeps what was typed", async ({ page, api }) => {
    api.answer("/audit/usage/credit", { status: 403, json: { detail: "a person's credential is needed" } });
    await page.goto("/ui/usage");
    const form = page.getByRole("form", { name: "Record a credit reading" });
    await form.getByLabel("Balance (USD)").fill("7");
    await form.getByRole("button").click();
    await expect(form.getByRole("status")).toContainText("Not recorded: 403 a person's credential is needed");
    await expect(form.getByLabel("Balance (USD)")).toHaveValue("7");
  });
});

test.describe("budget: burn and scheduled runs", () => {
  const SCHEDULED = /^Scheduled runs against the caps, next 7 days/;
  const scheduled = (page: Page) => page.locator("main section.card").filter({ has: page.getByRole("heading", { name: SCHEDULED }) });
  const unfold = (page: Page) => page.getByRole("button", { name: SCHEDULED }).click();

  test("the scheduled runs start folded, with the count in their heading", async ({ page }) => {
    await page.goto("/ui/usage");
    const head = page.getByRole("button", { name: SCHEDULED });
    await expect(head).toHaveAttribute("aria-expanded", "false");
    await expect(head).toContainText("7 of 22 short of a cap");
    await expect(scheduled(page).locator("tbody tr")).toHaveCount(0);
    await head.click();
    await expect(scheduled(page).locator("tbody tr")).toHaveCount(22);
    await page.reload(); // the choice is kept in this browser
    await expect(head).toHaveAttribute("aria-expanded", "true");
  });

  test("the runs short of a cap can be shown alone, and the choice is in the address", async ({ page }) => {
    await page.goto("/ui/usage");
    await unfold(page);
    await expect(page.getByText("7 of 22 runs are short of a cap")).toBeVisible();
    const only = page.getByLabel("Only runs short of a cap");
    await only.click(); // not check(): the box follows the address, which changes a moment after the click
    await expect(only).toBeChecked();
    await expect(page).toHaveURL(/\?show=short$/);
    const runs = scheduled(page).locator("tbody tr");
    await expect(runs).toHaveCount(7);
    await page.reload();
    await expect(runs).toHaveCount(7);
  });

  test("folded by hand, they still open for a failed read or a link to the runs short of a cap", async ({ page, api }) => {
    await page.goto("/ui/usage");
    const head = page.getByRole("button", { name: SCHEDULED });
    await head.click();
    await head.click(); // folded by hand: remembered
    await expect(head).toHaveAttribute("aria-expanded", "false");
    await page.goto("/ui/usage?show=short"); // the old forecast link's ?show= lands here
    await expect(scheduled(page).locator("tbody tr")).toHaveCount(7);
    await head.click(); // and folds again by hand
    await expect(head).toHaveAttribute("aria-expanded", "false");
    api.answer("/audit/usage/forecast.json", { status: 500, json: { detail: "no timers snapshot" } });
    await page.goto("/ui/usage");
    await expect(page.getByRole("alert").filter({ hasText: "no timers snapshot" })).toBeVisible();
  });

  test("a run with no history is unknown, not one that fits", async ({ page }) => {
    await page.goto("/ui/usage");
    await unfold(page);
    const wiki = scheduled(page).getByRole("row").filter({ hasText: "weekly wiki refresh" }).first();
    await expect(wiki).toContainText("unknown: no history for Wiki");
    await expect(wiki).not.toContainText("fits");
  });

  test("a forecast that can't be made doesn't say nothing is scheduled", async ({ page, api }) => {
    const f = fixture<object>("spend/forecast.json"); // with no ledger the answer leaves out caps and month_by_lane
    api.answer("/audit/usage/forecast.json", { json: { ...f, runs: [], problems: ["no spend ledger"], caps: undefined, month_by_lane: undefined } });
    await page.goto("/ui/usage");
    await expect(page.getByText("Unknown: the forecast can't be made")).toBeVisible();
    await expect(page.getByText("No scheduled paid run")).toBeHidden();
  });

  test("one part failing leaves the other", async ({ page, api }) => {
    api.answer("/audit/usage/forecast.json", { status: 500, json: { detail: "no timers snapshot" } });
    await page.goto("/ui/usage");
    await expect(page.getByRole("alert").filter({ hasText: "no timers snapshot" })).toBeVisible();
    await expect(page.getByText("by the 1 Dec reset, under the $90.00 cap")).toBeVisible();
  });

  test("the chart's numbers are in a table", async ({ page }) => {
    await page.goto("/ui/usage");
    await page.getByText("Show as table").click();
    await expect(row(page, "Month burn against the cap", "20 Nov")).toContainText("$50.40");
  });
});

test.describe("by lane and by model", () => {
  test("the range is in the address and goes to the API", async ({ page, api }) => {
    await page.goto("/ui/usage/lanes");
    const total = card(page, "Share by lane").getByText("total");
    await expect(total).toContainText("$65.73");
    await page.getByRole("button", { name: "7 days" }).click();
    await expect(page).toHaveURL(/\?range=7d$/);
    await expect(total).not.toContainText("$65.73");
    expect(api.calls.at(-1)).toBe("GET /audit/usage/lanes.json?range=7d");
    await page.reload();
    await expect(page.getByRole("button", { name: "7 days" })).toHaveAttribute("aria-pressed", "true");
  });

  test("an answer for a range no longer chosen is dropped", async ({ page }) => {
    let release = () => {};
    const held = new Promise<void>((r) => { release = r; });
    await page.route("**/audit/usage/lanes.json?range=7d", async (route) => { await held; await route.fallback().catch(() => {}); });
    await page.goto("/ui/usage/lanes");
    const total = card(page, "Share by lane").getByText("total");
    await expect(total).toContainText("$65.73");
    await page.getByRole("button", { name: "7 days" }).click();
    await page.getByRole("button", { name: "Budget month" }).click();
    release();
    await page.waitForTimeout(200);
    await expect(total).toContainText("$65.73");
  });

  test("by lane: the daily chart's numbers are behind View data, with a CSV of the same columns", async ({ page }) => {
    await page.goto("/ui/usage/lanes");
    const daily = card(page, "Spend per day, by lane");
    await expect(daily.getByRole("img", { name: /^Spend per day, stacked by lane/ })).toBeVisible();
    await expect(daily.locator("table")).toHaveCount(0); // the picture is on the page, the table a click away
    await daily.getByRole("button", { name: "View data" }).click();
    await expect(page).toHaveURL(/\/ui\/usage\/lanes\?data=daily$/);
    const window = page.getByRole("dialog", { name: "Spend per day, by lane" });
    await expect(window.locator("tbody tr")).toHaveCount(20);
    await expect(window.getByRole("row").filter({ hasText: "Mon 9 Nov" })).toContainText("$4.50");
    await expect(window.getByRole("row").filter({ hasText: "Mon 9 Nov" })).toContainText("$6.48");
    const [download] = await Promise.all([page.waitForEvent("download"), window.getByRole("button", { name: "CSV" }).click()]);
    expect(download.suggestedFilename()).toBe("usage-lanes-daily-2026-11-20.csv");
    const lines = readFileSync(await download.path(), "utf8").split("\r\n");
    expect(lines[0]).toBe("\uFEFFDay,Merge audits (Haiku),Nightly batch review,Conductor,Evals / manual,Pack loop,Wiki,Total");
    expect(lines).toHaveLength(22); // the headings, 20 days, and the last line's end
    expect(lines.find((l) => l.startsWith("2026-11-09,"))?.split(",")[4]).toBe("4.5"); // a number, not "$4.50"
    await page.keyboard.press("Escape");
    await expect(window).toBeHidden();
    await page.getByRole("button", { name: "7 days" }).click(); // a filter keeps working after the window
    await expect(page).toHaveURL(/\?range=7d$/);
  });

  test("by lane: the processes are bars with the table behind them, and a lane is explained where it is named", async ({ page }) => {
    await page.goto("/ui/usage/lanes");
    const processes = card(page, "Hungriest processes");
    await expect(processes.getByRole("img", { name: /^Spend per process, the most expensive first: pack_loop · pack:lantern, \$12\.47/ })).toBeVisible();
    await processes.getByRole("button", { name: "View data" }).click();
    const window = page.getByRole("dialog", { name: "Hungriest processes" });
    await expect(window.getByRole("row").filter({ hasText: "pack_loop · pack:lantern" })).toContainText("$0.28"); // $12.468 over 44 calls
    await window.getByRole("button", { name: "About $/call" }).hover();
    await expect(page.getByRole("tooltip").filter({ hasText: "Spend divided by calls" })).toBeVisible();
    await page.keyboard.press("Escape");
    await window.getByRole("button", { name: "Close" }).click();
    await page.getByRole("button", { name: "About spend per day, by lane" }).focus();
    await expect(page.getByRole("tooltip").filter({ hasText: /^What a model call was for/ })).toBeVisible();
    await card(page, "Hungriest hours").getByRole("button", { name: "About mostly" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "The lane that spent the most in that hour." })).toBeVisible();
  });

  test("by lane fits a phone, with a window open too", async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto("/ui/usage/lanes");
    await expect(card(page, "Share by lane").getByText("total")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
    await card(page, "Hungriest processes").getByRole("button", { name: "View data" }).click();
    const box = (await page.getByRole("dialog", { name: "Hungriest processes" }).boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0);
    expect(box.x + box.width).toBeLessThanOrEqual(390);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  });

  test("a provider's card stays folded after a reload", async ({ page }) => {
    await page.goto("/ui/usage/models");
    const fold = page.getByRole("button", { name: /^xAI \(Grok\)/ });
    await fold.click();
    await expect(fold).toHaveAttribute("aria-expanded", "false");
    await page.reload();
    await expect(fold).toHaveAttribute("aria-expanded", "false");
  });
});

test.describe("by agent", () => {
  test("switches between the month and 7 days, and unknown spend is never $0", async ({ page, api }) => {
    await page.goto("/ui/usage/agents");
    const table = card(page, "Every agent").locator("tbody tr");
    await expect(table.filter({ hasText: "claude-code:claude-opus-5.5" })).toContainText("$37.20");
    await expect(card(page, "Spend per agent")).toContainText("$1.50 of pack-loop spend that names no agent");
    await page.getByRole("button", { name: "Last 7 days" }).click();
    await expect(page).toHaveURL(/window=7d/);
    await expect(table.filter({ hasText: "claude-code:claude-opus-5.5" })).toContainText("$12.40");
    await expect(table.filter({ hasText: "cursor:grok-4.7" })).toContainText("not recorded");
    await expect(table.filter({ hasText: "cursor:grok-4.7" })).not.toContainText("$0");
    expect([...new Set(api.calls.map((c) => c.replace(/\?.*$/, "")))]).toEqual(["GET /audit/agents/usage.json"]);
  });

  test("a caller that isn't an agent is never charged, and spend naming no agent shows with none charged", async ({ page, api }) => {
    const u = fixture<{ rows: { kind: string; windows: Record<string, { spend_usd: number | null }> }[] }>("agents/usage.json");
    await page.goto("/ui/usage/agents");
    const shared = card(page, "Every agent").locator("tbody tr").filter({ hasText: "shared token" });
    await expect(shared).toContainText("—");
    await expect(shared).not.toContainText("not recorded");
    const none = u.rows.map((r) => ({ ...r, windows: Object.fromEntries(Object.entries(r.windows).map(([k, w]) => [k, { ...w, spend_usd: null }])) }));
    api.answer("/audit/agents/usage.json", { json: { ...u, rows: none } });
    await page.reload();
    await expect(card(page, "Spend per agent")).toContainText("No agent spend recorded in this window.");
    await expect(card(page, "Spend per agent")).toContainText("$1.50 of pack-loop spend that names no agent");
  });

  test("an unreadable ledger is unknown spend, not none", async ({ page, api }) => {
    api.answer("/audit/agents/usage.json", { json: { ...fixture<object>("agents/usage.json"), ledger_readable: false } });
    await page.goto("/ui/usage/agents");
    await expect(page.getByRole("alert").filter({ hasText: "Spend ledger unreadable" })).toBeVisible();
    await expect(card(page, "Every agent").locator("tbody tr").first()).toContainText("unknown");
  });

  test("links to what each agent did, and back", async ({ page }) => {
    await page.goto("/ui/usage/agents");
    await page.getByRole("main").getByRole("link", { name: "agent activity" }).click();
    await expect(page.getByRole("heading", { name: "Agent activity" })).toBeVisible();
    await page.getByRole("main").getByRole("link", { name: "spend by agent" }).click();
    await expect(page.getByRole("heading", { name: "Spend by agent" })).toBeVisible();
  });
});

test.describe("cost efficiency", () => {
  test("keeps estimates apart from backed money", async ({ page }) => {
    await page.goto("/ui/cost");
    const title = "Cost per successful outcome";
    await expect(row(page, title, "Pack-loop session").first()).toContainText("$1.27 [$1.20–$1.40]");
    // Zero successes: $/success is undefined, not a finite floor with an open upper bound.
    await expect(row(page, title, "gemini-4-neon")).not.toContainText("$0.68");
    await expect(row(page, title, "gemini-4-neon")).not.toContainText("∞");
    await expect(row(page, title, "Interactive").first()).toContainText("$29.60 est.");
    await expect(page.getByText("This report was built")).toBeHidden(); // it is from last night
    const basis = page.getByRole("button", { name: "Cost basis and caveats" });
    await expect(page.getByText("2 sessions were costed that way")).toBeHidden();
    await basis.click();
    await expect(page.getByText("2 sessions were costed that way")).toBeVisible();
  });

  test("says when the ledger can't be read", async ({ page, api }) => {
    api.answer("/audit/cost/efficiency.json", { json: { ...fixture<object>("spend/cost.json"), ledger_readable: false } });
    await page.goto("/ui/cost");
    await expect(page.getByRole("alert").filter({ hasText: "Spend ledger unreadable" })).toBeVisible();
  });
});

test("cost nobody could price is unknown, never $0", async ({ page, api }) => {
  type Cost = { efficiency: object[]; waste: object; estimates: object };
  const c = fixture<Cost>("spend/cost.json");
  api.answer("/audit/cost/efficiency.json", { json: { ...c, ledger_readable: false, lanes_without_outcome: [],
    efficiency: c.efficiency.map((e) => ({ ...e, priced: 0, priced_share: 0, usd: null, mean_usd: null, usd_per_success: null, usd_per_success_interval: null })),
    waste: { ...c.waste, session_usd: 0, wasted_usd: 0, wasted_share: null }, estimates: { ...c.estimates, units_estimated: 0, by_agent_week: [] } } });
  await page.goto("/ui/cost");
  const kpis = page.getByRole("group", { name: "Headline numbers" });
  await expect(kpis).toContainText("no session has a backed cost");
  await expect(kpis).not.toContainText("$0.00");
  await expect(card(page, "Waste: spend that achieved nothing")).toContainText("none has a backed cost");
  await expect(page.getByText("unknown: the spend ledger could not be read")).toBeVisible();
});

test.describe("pack savings", () => {
  test("sorts by a heading, kept in the address", async ({ page }) => {
    await page.goto("/ui/pack-savings");
    const first = card(page, "Per repo").locator("tbody tr").first();
    await expect(first).toContainText("forge");
    await page.getByRole("button", { name: "Saving vs targeted" }).press("Enter");
    // orchard has no saving figure: a missing figure sorts last, so the lowest real one leads.
    await expect(first).toContainText("lantern");
    await page.getByRole("button", { name: "Bundle" }).click();
    await expect(first).toContainText("harbour");
    await expect(page).toHaveURL(/sort=bundle_tokens/);
    await page.reload();
    await expect(first).toContainText("harbour");
  });

  test("a failed history leaves the measurement", async ({ page }) => {
    await page.route("**/audit/pack-savings.json?history=true", (r) => r.fulfill({ status: 500, json: { detail: "history file is broken" } }));
    await page.goto("/ui/pack-savings");
    await expect(page.getByRole("alert").filter({ hasText: "history file is broken" })).toBeVisible();
    await expect(page.getByText("6.4× smaller")).toBeVisible();
  });

  test("copes with no measurement, and with one where no pack cites a readable file", async ({ page, api }) => {
    api.answer("/audit/pack-savings.json", { json: { ...fixture<object>("spend/pack-savings.json"), per_pack: { packs: 0 } } });
    await page.goto("/ui/pack-savings");
    await expect(page.getByText("no pack cites a file that could be read")).toBeVisible();
    api.answer("/audit/pack-savings.json", { status: 404, json: { detail: "none yet" } });
    await page.reload();
    await expect(page.getByText("No measurement yet.")).toBeVisible();
  });
});

for (const path of [...Object.keys(PAGES), "/ui/usage/agents", "/ui/cost", "/ui/pack-savings"]) {
  test(`${path} fits a phone without sideways scrolling`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.locator("main table").first()).toBeAttached();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}
