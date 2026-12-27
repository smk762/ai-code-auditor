import { readFileSync } from "node:fs";
import type { Page } from "@playwright/test";
import { expect, fixture, test } from "./mock";

const card = (page: Page, title: string) => page.locator("main section.card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });
const row = (page: Page, title: string, text: string) => card(page, title).getByRole("row").filter({ hasText: text });
const item = (page: Page, title: string, text: string) => card(page, title).getByRole("listitem").filter({ hasText: text });
/** Opens a card's "View data" window (or the link named `link`) and answers a way to find its rows. */
async function viewData(page: Page, title: string, window = title, link = "View data") {
  await card(page, title).getByRole("button", { name: link, exact: true }).click();
  const dialog = page.getByRole("dialog", { name: window });
  await expect(dialog).toBeVisible();
  return (text: string) => dialog.locator("tbody tr").filter({ hasText: text });
}
const closeData = (page: Page) => page.getByRole("dialog").getByRole("button", { name: "Close", exact: true }).click();

test.beforeEach(({ page }) => page.clock.setFixedTime(new Date("2026-11-20T14:10:00Z")));

const PAGES = { "/ui/usage": "budget", "/ui/usage/lanes": "lanes", "/ui/usage/models": "models", "/ui/usage/google": "google" };
for (const [path, name] of Object.entries(PAGES)) {
  test(`${path} reads only its own part of the usage data`, async ({ page, api }) => {
    await page.goto(path);
    await expect(page.locator("main .card").first()).toBeVisible();
    const own = [`/audit/usage/${name}.json`, ...(name === "budget" ? ["/audit/usage/burn.json", "/audit/usage/forecast.json", "/audit/usage/windows.json"] : [])].sort();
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
    const bill = card(page, "Bill by service");
    await expect(bill.getByRole("img", { name: /^Cost and credits per Google Cloud service; net \$13\.65/ })).toBeVisible();
    await expect(bill).toContainText("$13.65 net: $17.90 cost, −$4.25 credits");
    await expect(bill.locator("table")).toHaveCount(0); // the picture is on the page, the table a click away
    const services = await viewData(page, "Bill by service");
    await expect(services("Vertex AI")).toContainText("−$2.00");
    await closeData(page);
    await expect(item(page, "Requests, last 24 hours", "generativelanguage")).toHaveCount(0); // bars, not a list
    await expect(card(page, "Requests, last 24 hours")).toContainText("412 · 18 in the last hour · 7 failed");
    const requests = await viewData(page, "Requests, last 24 hours");
    await expect(requests("generativelanguage")).toContainText("apikey:11111111");
  });

  test("two keys in one project are two bars that each name their key", async ({ page, api }) => {
    const g = fixture<{ live: { requests: { credential: string }[] } }>("spend/google.json");
    const first = g.live.requests[0]!;
    api.answer("/audit/usage/google.json", { json: { ...g, live: { ...g.live, requests: [first, { ...first, credential: "apikey:99999999", day: 40, hour: 2, failed: 0 }, ...g.live.requests.slice(1)] } } });
    await page.goto("/ui/usage/google");
    const requests = card(page, "Requests, last 24 hours");
    await expect(requests.locator(".bars > div").filter({ hasText: "apikey:11111111" })).toContainText("412 · 18 in the last hour");
    await expect(requests.locator(".bars > div").filter({ hasText: "apikey:99999999" })).toContainText("40 · 2 in the last hour");
    await expect(requests.locator(".bars > div").filter({ hasText: "bigquery" })).not.toContainText("no key"); // alone in its project: no key to tell apart
  });

  test("a limit is a meter, and one nobody read is hatched and unknown, never an empty bar", async ({ page }) => {
    await page.goto("/ui/usage/google");
    const minute = item(page, "Gemini tokens and limits", "per minute");
    await expect(minute.getByRole("img", { name: "gemini-4-neon: 960,000 of 1,000,000 used" })).toBeVisible();
    await expect(minute).toContainText("3 refused in the last 24 h");
    const daily = item(page, "Gemini tokens and limits", "per day");
    await expect(daily).toContainText("412 of a limit that is unknown"); // no limit read is not 0
    await expect(daily.getByRole("img", { name: "gemini-4-neon: the limit was not read" })).toHaveClass(/unread/);
    await expect(daily.locator(".meter > i")).toHaveCount(0);
    await card(page, "Antigravity quotas").getByRole("button", { name: "About antigravity quotas" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^A rolling allowance of use/ })).toBeVisible();
  });

  test("never shows what was left of a window that has reset since", async ({ page }) => {
    await page.goto("/ui/usage/google");
    const quota = item(page, "Antigravity quotas", "Gemini Models");
    await expect(quota.filter({ hasText: "5 hours" })).toContainText("unknown");
    await expect(quota.filter({ hasText: "5 hours" })).not.toContainText("3%");
    await expect(quota.filter({ hasText: "5 hours" }).getByRole("img", { name: "Gemini Models, 5 hours: what is left is unknown" })).toHaveClass(/unread/);
    await expect(quota.filter({ hasText: "weekly" })).toContainText("9% left");
    await expect(quota.filter({ hasText: "weekly" }).getByRole("img", { name: "Gemini Models, weekly: 9% left" })).toBeVisible();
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
    await expect(item(page, "Antigravity quotas", "All Models")).toContainText("40%");
    await expect(item(page, "Antigravity quotas", "All Models")).not.toContainText("not started");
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
    // nor an empty bar: a hatched one, where a provider with a reading has a meter of what is used
    await expect(row(page, title, "Google Gemini").getByRole("img", { name: /no credit reading/ })).toHaveClass(/unread/);
    await expect(row(page, title, "Anthropic").getByRole("img", { name: "Anthropic (Claude): $5.80 of the $60.00 reading spent since it was taken" })).toBeVisible();
    await expect(row(page, title, "Anthropic")).toContainText("3.2 d ago"); // a reading says how old it is
    await expect(row(page, title, "xAI")).toContainText("before the 1 Dec reset");
    await card(page, title).getByRole("button", { name: "About credit left" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^The provider account's prepaid balance/ })).toBeVisible();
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

test.describe("budget: plan windows", () => {
  const TITLE = "Plan windows: use against time left";
  type Win = { group: string; window: string; projection: Record<string, unknown> | null } & Record<string, unknown>;
  const answer = fixture<{ windows: Win[] }>("spend/windows.json");
  const win = (page: Page, group: string, length: string) => item(page, TITLE, `${group} · ${length}`);
  /** The fixture with one window's fields changed. */
  const having = (group: string, window: string, change: (w: Win) => Partial<Win>) =>
    ({ json: { ...answer, windows: answer.windows.map((w) => (w.group === group && w.window === window ? { ...w, ...change(w) } : w)) } });

  test("a window that runs out says when, how fast it is used, and what the forecast rests on", async ({ page }) => {
    await page.goto("/ui/usage");
    const weekly = win(page, "Gemini Models", "weekly");
    for (const s of ["90.8% used", "57.2% of the time gone", "1.94% an hour recently", "0.94% an hour so far", "Runs out before the reset", "(in 4 h)", "resets in 2 d",
      "from 5 readings over 20 h", "The rate so far agrees: runs out"]) await expect(weekly).toContainText(s);
    await expect(weekly.getByRole("img", { name: "Gemini Models, weekly: 90.8% used, 57.2% of its time gone; at the recent rate it runs out before the reset" })).toBeVisible();
    const spare = win(page, "Claude and GPT models", "weekly");
    await expect(spare).toContainText("Spare");
    await expect(spare).toContainText("24.1% used by the reset, 75.9% left over");
    await expect(spare.locator(".status.warn, .status.critical")).toHaveCount(0); // spare is not a fault
  });

  test("a window never read, or reset since, is unknown and hatched, never 0% or fine", async ({ page }) => {
    await page.goto("/ui/usage");
    for (const [group, length, why] of [["Claude plan", "5 hours", "no reading yet"], ["Grok plan", "weekly", "the window has reset since it was read"]] as const) {
      const w = win(page, group, length);
      await expect(w).toContainText("unknown");
      await expect(w).toContainText(`No forecast${why}`);
      await expect(w).not.toContainText("%");
      await expect(w.getByRole("img")).toHaveClass(/unread/);
    }
    await expect(win(page, "Claude plan", "5 hours")).toContainText("never read");
    await expect(win(page, "Grok plan", "weekly")).toContainText("stale");
    await expect(win(page, "Claude and GPT models", "5 hours")).toContainText("0% used"); // read as unused: a real 0
  });

  test("a stale reading is marked stale, with no forecast", async ({ page, api }) => {
    api.answer("/audit/usage/windows.json", having("Gemini Models", "weekly", () => ({ stale: true, projection: null, verdict: null,
      no_projection: { code: "stale", text: "the last reading is 3.0 h old" } })));
    await page.goto("/ui/usage");
    const weekly = win(page, "Gemini Models", "weekly");
    await expect(weekly).toContainText("stale");
    await expect(weekly).toContainText("No forecastthe last reading is 3.0 h old");
    await expect(weekly.getByRole("img", { name: /90\.8% used when last read, which is stale/ })).toHaveClass(/old/);
    await expect(weekly).not.toContainText("Runs out");
  });

  test("a forecast the window's other rate disputes is marked unsure, and a past time isn't one to come", async ({ page, api }) => {
    api.answer("/audit/usage/windows.json", having("Gemini Models", "weekly", (w) => ({ projection: { ...w.projection, runs_out_at: "2026-11-20T14:00:00Z",
      at_so_far_rate: { projected_used_pct: 70, runs_out_at: null, verdict: "spare", agrees: false } } })));
    await page.goto("/ui/usage");
    await expect(win(page, "Gemini Models", "weekly").locator(".status.warn")).toHaveText("Unsure: at the rate so far, 70% used by the reset");
    await expect(win(page, "Gemini Models", "weekly")).toContainText("(that time has passed)");
  });

  test("its numbers are behind View data, and a failed read leaves the rest of the page", async ({ page, api }) => {
    await page.goto("/ui/usage");
    const data = await viewData(page, TITLE, "Plan windows");
    await expect(data("Gemini Models").filter({ hasText: "weekly" })).toContainText("230.29");
    await expect(data("Claude plan").filter({ hasText: "5 hours" })).toContainText("Unknown: no reading yet.");
    await closeData(page);
    await card(page, TITLE).getByRole("button", { name: /^About plan windows/ }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^An allowance in a provider's plan/ })).toBeVisible();
    api.answer("/audit/usage/windows.json", { status: 500, json: { detail: "history unreadable" } });
    await page.reload();
    await expect(card(page, TITLE)).toContainText("history unreadable");
    await expect(page.getByRole("group", { name: "This budget month" })).toContainText("$50.40");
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

  test("the chart's numbers are in a table behind View data", async ({ page }) => {
    await page.goto("/ui/usage");
    const burn = card(page, "Month burn against the cap");
    await expect(burn.getByRole("img", { name: /^Cumulative spend this budget month: \$50\.40 so far/ })).toBeVisible();
    await expect(burn.locator("table")).toHaveCount(0);
    const days = await viewData(page, "Month burn against the cap");
    await expect(page).toHaveURL(/\/ui\/usage\?data=burn$/);
    await expect(days("20 Nov")).toContainText("$50.40");
    await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(30);
  });

  test("the scheduled runs explain their headings", async ({ page }) => {
    await page.goto("/ui/usage");
    await unfold(page);
    await scheduled(page).getByRole("button", { name: "About short of" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^A cap or a credit reading that will not cover the run/ })).toBeVisible();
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
    await window.getByRole("button", { name: "Close", exact: true }).click();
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

  test("by model: this month against last is a chart, with every model's figures behind it", async ({ page }) => {
    await page.goto("/ui/usage/models");
    const months = card(page, "This month against last, per model");
    await expect(months.getByRole("img", { name: /^Spend per model, this budget month against the last: \$65\.73 so far against \$81\.10/ })).toBeVisible();
    await expect(months).toContainText("Last month, $81.10");
    await expect(months.locator("table")).toHaveCount(0);
    const models = await viewData(page, "This month against last, per model");
    await expect(page).toHaveURL(/\/ui\/usage\/models\?data=months$/);
    await expect(models("claude-opus-5-5")).toContainText("$30.23");
    await expect(models("claude-opus-5-5")).toContainText("$34.15");
    const [download] = await Promise.all([page.waitForEvent("download"), page.getByRole("dialog").getByRole("button", { name: "CSV" }).click()]);
    const lines = readFileSync(await download.path(), "utf8").split("\r\n");
    expect(lines[0]).toBe("\uFEFFProvider,Model,\"Spend, this month\",\"Calls, this month\",\"Input tokens, this month\",\"Output tokens, this month\",\"Spend, last month\",\"Calls, last month\",\"Input tokens, last month\",\"Output tokens, last month\"");
    expect(lines.find((l) => l.includes("claude-opus-5-5"))).toBe("Anthropic (Claude),claude-opus-5-5,30.234,132,10096000,647000,34.1528,201,9825400,918000");
  });

  test("by model: a provider's month is a meter against its cap, and its models are a click away", async ({ page }) => {
    await page.goto("/ui/usage/models");
    const gemini = page.locator("main section.card").filter({ has: page.getByRole("button", { name: /^Google Gemini/ }) });
    await expect(gemini.getByRole("img", { name: "Google Gemini: $9.07 of the $8.00 cap spent this budget month" })).toBeVisible();
    await expect(gemini).toContainText("at the cap · 113% of $8.00");
    await expect(gemini.locator("table")).toHaveCount(0);
    await gemini.getByRole("button", { name: "View models" }).click();
    await expect(page.getByRole("dialog", { name: "Google Gemini: models, budget month" }).getByRole("row").filter({ hasText: "gemini-4-neon" })).toContainText("$9.07");
  });

  test("by model: a cap of $0 is a full bar at the cap, never an empty one", async ({ page, api }) => {
    const m = fixture<{ providers: { id: string; cap: number | null }[] }>("spend/models.json");
    api.answer("/audit/usage/models.json", { json: { ...m, providers: m.providers.map((p) => (p.id === "gemini" ? { ...p, cap: 0 } : p)) } });
    await page.goto("/ui/usage/models");
    const gemini = page.locator("main section.card").filter({ has: page.getByRole("button", { name: /^Google Gemini/ }) });
    await expect(gemini).toContainText("at the cap · 100% of $0.00");
    await expect(gemini.getByRole("img", { name: "Google Gemini: $9.07 of the $0.00 cap spent this budget month" }).locator("i")).toHaveAttribute("style", /width: 100%/);
  });

  test("by model: a zero cap with no spend is not shown at the cap", async ({ page, api }) => {
    const m = fixture<{ providers: { id: string; cap: number | null; month: { cost: number } }[] }>("spend/models.json");
    api.answer("/audit/usage/models.json", { json: { ...m, providers: m.providers.map((p) => (p.id === "gemini" ? { ...p, cap: 0, month: { ...p.month, cost: 0 } } : p)) } });
    await page.goto("/ui/usage/models");
    const gemini = page.locator("main section.card").filter({ has: page.getByRole("button", { name: /^Google Gemini/ }) });
    await expect(gemini).toContainText("$0.00 of the $0.00 cap this month");
    // A zero allowance is a real cap once there is spend, but an untouched one is not an alert.
    await expect(gemini).not.toContainText("at the cap");
    await expect(gemini.locator(".status.critical")).toHaveCount(0);
    await expect(gemini.getByText("100% of $0.00")).toBeVisible();
    await expect(gemini.getByRole("img", { name: "Google Gemini: $0.00 of the $0.00 cap spent this budget month" })).toBeVisible();
  });
});

test.describe("by agent", () => {
  /** The "every agent" window's rows: open it first. */
  const everyAgent = (page: Page) => page.getByRole("dialog", { name: "Every agent" }).locator("tbody tr");
  const open = (page: Page) => card(page, "Spend per agent").getByRole("button", { name: "View every agent" }).click();

  test("switches between the month and 7 days, and unknown spend is never $0", async ({ page, api }) => {
    await page.goto("/ui/usage/agents");
    await expect(card(page, "Spend per agent")).toContainText("$37.20 · 83%");
    await expect(card(page, "Spend per agent").locator("table")).toHaveCount(0); // the bars say it; the table is a click away
    await open(page);
    await expect(everyAgent(page).filter({ hasText: "claude-code:claude-opus-5.5" })).toContainText("$37.20");
    await closeData(page);
    await expect(card(page, "Spend per agent")).toContainText("$1.50 of pack-loop spend that names no agent");
    await page.getByRole("button", { name: "Last 7 days" }).click();
    await expect(page).toHaveURL(/window=7d/);
    await expect(card(page, "Spend per agent")).toContainText("$12.40");
    // an agent the ledger never charged is named on the page, in words, and never as $0
    const unrecorded = card(page, "Not in the bars").getByRole("listitem").filter({ hasText: /^Not recorded/ });
    await expect(unrecorded).toContainText("cursor:grok-4.7");
    // a bar isn't all an agent spent: its interactive sessions are named as missing
    await expect(card(page, "Not in the bars").getByRole("listitem").filter({ hasText: /^Interactive sessions/ })).toContainText("agents with a bar too");
    await expect(card(page, "Not in the bars")).not.toContainText("$0");
    await open(page);
    await expect(everyAgent(page).filter({ hasText: "claude-code:claude-opus-5.5" })).toContainText("$12.40");
    await expect(everyAgent(page).filter({ hasText: "cursor:grok-4.7" })).toContainText("not recorded");
    await expect(everyAgent(page).filter({ hasText: "cursor:grok-4.7" })).not.toContainText("$0");
    expect([...new Set(api.calls.map((c) => c.replace(/\?.*$/, "")))]).toEqual(["GET /audit/agents/usage.json"]);
  });

  test("a caller that isn't an agent is never charged, and spend naming no agent shows with none charged", async ({ page, api }) => {
    const u = fixture<{ rows: { kind: string; windows: Record<string, { spend_usd: number | null }> }[] }>("agents/usage.json");
    await page.goto("/ui/usage/agents");
    await expect(card(page, "Not in the bars").getByRole("listitem").filter({ hasText: /^Never charged/ })).toContainText("shared token");
    await open(page);
    const shared = everyAgent(page).filter({ hasText: "shared token" });
    await expect(shared).toContainText("—");
    await expect(shared).not.toContainText("not recorded");
    await expect(everyAgent(page).filter({ hasText: "no agent named" })).toContainText("$1.50");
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
    await expect(card(page, "Not in the bars")).toContainText("Unknown for every agent");
    // an agent whose spend couldn't be read is not one the ledger "has never charged"
    await expect(card(page, "Not in the bars")).not.toContainText("Not recorded");
    await open(page);
    await expect(everyAgent(page).first()).toContainText("unknown");
    await expect(everyAgent(page).first()).not.toContainText("$");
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
  test("splits cost by the PR's own size, and shows each tier's spread", async ({ page }) => {
    await page.goto("/ui/cost");
    const bySize = page.locator("section", { has: page.getByRole("heading", { name: "Cost per success by PR size" }) });
    await expect(bySize.getByRole("row").filter({ hasText: "100-249" })).toContainText("$1.15");
    const byTier = page.locator("section", { has: page.getByRole("heading", { name: "Sessions per tier by PR size" }) });
    await expect(byTier.getByRole("row").filter({ hasText: "LOW" })).toContainText("96 of 100 with a PR");
  });

  test("a report built before the size bands shows no size cards", async ({ page, api }) => {
    const c = fixture<Record<string, unknown>>("spend/cost.json");
    api.answer("/audit/cost/efficiency.json", { json: { ...c, size_bands: [], efficiency_by_size: [], size_by_tier: [] } });
    await page.goto("/ui/cost");
    await expect(page.getByRole("heading", { name: "Cost efficiency" })).toBeVisible();
    await expect(page.getByRole("heading", { name: "Cost per success by PR size" })).toHaveCount(0);
  });

  test("keeps estimates apart from backed money", async ({ page }) => {
    await page.goto("/ui/cost");
    const title = "Cost per successful outcome";
    // on the page: a line per model and tier, with the interval drawn and said
    const opus = item(page, title, "opus-5-5").filter({ hasText: "high tier" });
    await expect(opus).toContainText("high tier · n 42");
    await expect(opus.getByRole("img", { name: "opus-5-5, high tier: $1.27 ($1.20 to $1.40) of backed cost per success" })).toBeVisible();
    await expect(opus.getByRole("img", { name: "opus-5-5, high tier: success 90% (82% to 96%), n 42" })).toBeVisible();
    await expect(opus.getByRole("img", { name: "Resolved 30, Correct verdict 8, Nothing 4" })).toBeVisible();
    // Zero successes: $/success is undefined, not a finite floor with an open upper bound.
    const neon = item(page, title, "gemini-4-neon");
    await expect(neon).toContainText("no success to divide by");
    await expect(neon).not.toContainText("$");
    // interactive work has no backed cost: it is "not priced", and its estimate is words, off the axis
    await card(page, title).getByRole("button", { name: /^Interactive work/ }).click();
    await expect(page).toHaveURL(/\?work=interactive$/);
    await expect(item(page, title, "opus-5-5")).toContainText("not priced · about $1.23 est.");
    await expect(item(page, title, "opus-5-5").getByRole("img", { name: /backed cost per success/ })).toHaveCount(0);
    await expect(item(page, title, "grok-4.7")).toContainText("not priced");
    await expect(item(page, title, "grok-4.7")).not.toContainText("$");
    // behind View data: every kind of work, the interval's bounds in columns of their own
    const cells = await viewData(page, title);
    await expect(cells("CI fix session")).toHaveCount(1);
    await expect(cells("Interactive")).toHaveCount(2);
    for (const s of ["$1.27", "$1.20", "$1.40"]) await expect(cells("Pack-loop session").first()).toContainText(s);
    await expect(cells("gemini-4-neon")).not.toContainText("$0.68");
    await expect(cells("gemini-4-neon")).not.toContainText("no upper bound");
    await expect(cells("Interactive").first()).toContainText("$29.60 est.");
    await page.getByRole("dialog").getByRole("button", { name: "About backed $" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^Money a spend ledger row or a run log records/ })).toBeVisible();
    await page.keyboard.press("Escape");
    await closeData(page);
    await expect(page.getByText("This report was built")).toBeHidden(); // it is from last night
    const basis = page.getByRole("button", { name: "Cost basis and caveats", exact: true });
    await expect(page.getByText("2 sessions were costed that way")).toBeHidden();
    await basis.click();
    await expect(page.getByText("2 sessions were costed that way")).toBeVisible();
  });

  test("says when the ledger can't be read", async ({ page, api }) => {
    api.answer("/audit/cost/efficiency.json", { json: { ...fixture<object>("spend/cost.json"), ledger_readable: false } });
    await page.goto("/ui/cost");
    await expect(page.getByRole("alert").filter({ hasText: "Spend ledger unreadable" })).toBeVisible();
  });

  test("waste is a share, its causes ranked, and the rules behind it carry their intervals", async ({ page }) => {
    await page.goto("/ui/cost");
    const waste = card(page, "Waste: spend that achieved nothing");
    await expect(waste.getByRole("img", { name: "18% of backed session spend achieved nothing" })).toBeVisible();
    await expect(waste).toContainText("$15.26 of $86.65 · 18%");
    await expect(waste).toContainText("22 of 134 ended in nothing");
    await expect(waste).toContainText("the cited code has changed since the finding");
    await waste.getByRole("button", { name: "About the pre-flight" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^A free check, just before a paid session/ })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(card(page, "What the wasted work ended in").getByRole("img", { name: /^Sessions that ended in nothing, by cause/ })).toBeVisible();
    const causes = await viewData(page, "What the wasted work ended in");
    await expect(causes("validate_patch failed: tests red")).toContainText("$7.83");
    await expect(causes("validate_patch failed: tests red")).toContainText("$1.10 est.");
    await closeData(page);
    await expect(card(page, "Scanner rules judged wrong most often").getByRole("img", { name: /^Wontfix share per scanner rule, with its interval/ })).toBeVisible();
    const rules = await viewData(page, "Scanner rules judged wrong most often");
    for (const s of ["86%", "65%", "95%"]) await expect(rules("semgrep:open-without-close")).toContainText(s);
    await closeData(page);
    const repeats = card(page, "Rules worked again after a wontfix");
    await expect(repeats).toContainText("still scanned");
    await expect(repeats).toContainText("excluded now");
    await expect(repeats.locator("table")).toHaveCount(0);
    const offenders = await viewData(page, "Rules worked again after a wontfix");
    await expect(offenders("bandit:B108")).toContainText("yes");
    await expect(page.getByRole("dialog").locator("thead th")).toHaveCount(12);
  });

  test("causes that only interactive work ended in draw no empty chart: the page says so and keeps the data", async ({ page, api }) => {
    const c = fixture<{ waste: { by_cause: object[] } }>("spend/cost.json");
    api.answer("/audit/cost/efficiency.json", { json: { ...c, waste: { ...c.waste, by_cause: c.waste.by_cause.map((g) => ({ ...g, units: 2, sessions: 0 })) } } });
    await page.goto("/ui/cost");
    const causes = card(page, "What the wasted work ended in");
    await expect(causes).toContainText("no session ended in nothing");
    await expect(causes.getByRole("img")).toHaveCount(0);
    const rows = await viewData(page, "What the wasted work ended in");
    await expect(rows("validate_patch failed: tests red")).toHaveCount(1);
  });

  test("a cheaper model is judged by the server: the page draws the interval and repeats the verdict", async ({ page, api }) => {
    await page.goto("/ui/cost");
    const title = "Cheaper-model candidates";
    const low = item(page, title, "low tier");
    await expect(low.getByRole("img", { name: "claude-haiku-5-5 against claude-sonnet-5-5: −17 pts observed, interval −38 pts to +4 pts" })).toBeVisible();
    await expect(low).toContainText("insufficient data: the interval spans the margin");
    await expect(low).toContainText("n 20 vs 22 · needs 214 per model");
    await expect(item(page, title, "medium tier")).toContainText("cheaper model holds");
    await expect(item(page, title, "high tier")).toContainText("cheaper model loses");
    await card(page, title).getByRole("button", { name: "About the verdict" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^Holds: the whole interval/ })).toBeVisible();
    await page.keyboard.press("Escape");
    const pairs = await viewData(page, title);
    await expect(pairs("randomised")).toContainText("−38 pts");
    // a pair with too few sessions has no interval: it draws none, and still says the server's verdict
    const c = fixture<{ cheaper_model: object[] }>("spend/cost.json");
    api.answer("/audit/cost/efficiency.json", { json: { ...c, cheaper_model: c.cheaper_model.map((p) => ({ ...p, success_diff_interval: null, verdict: "insufficient (n=4 vs 17, need 384 each)" })) } });
    await page.goto("/ui/cost");
    await expect(item(page, title, "low tier")).toContainText("no interval: too few sessions");
    await expect(item(page, title, "low tier")).toContainText("insufficient (n=4 vs 17, need 384 each)");
    await expect(item(page, title, "low tier").getByRole("img")).toHaveCount(0);
  });

  test("a verdict the resolved share decided says so beside the success interval it wasn't read from", async ({ page, api }) => {
    const c = fixture<{ cheaper_model: { tier: string }[] }>("spend/cost.json");
    api.answer("/audit/cost/efficiency.json", { json: { ...c, cheaper_model: c.cheaper_model.map((p) => (p.tier !== "medium" ? p
      : { ...p, verdict: "cheaper model loses", verdict_resolved: "cheaper model loses", resolved_diff_interval: [-0.41, -0.12] })) } });
    await page.goto("/ui/cost");
    const medium = item(page, "Cheaper-model candidates", "medium tier");
    await expect(medium).toContainText("cheaper model loses");
    await expect(medium).toContainText("decided by the resolved share (−41 pts to −12 pts), not the success share drawn here, which alone reads: cheaper model holds");
    await expect(item(page, "Cheaper-model candidates", "high tier")).not.toContainText("decided by the resolved share");
  });

  test("estimates are drawn beside backed money, per agent, and never as one figure", async ({ page }) => {
    await page.goto("/ui/cost");
    const title = "Estimated cost of unpriced work";
    const estimates = card(page, title);
    await expect(estimates.getByRole("img", { name: /^claude-opus, per week: backed \$48\.30; estimated and never added to it, \$0\.00 for plan sessions and \$29\.60 for interactive work/ })).toBeVisible();
    await expect(estimates.getByRole("img", { name: /^claude-sonnet, per week: backed \$8\.15/ })).toBeVisible();
    await expect(estimates.locator("figure")).toHaveCount(2); // grok has units and no figure to draw, idle has nothing
    await expect(estimates).not.toContainText("$77.90"); // backed plus estimated is never worked out
    await expect(estimates).toContainText("No price, so no estimate: grok-4.7");
    const weeks = await viewData(page, title);
    await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(4);
    await expect(weeks("2026-W46")).toContainText("$19.48 est.");
    await expect(weeks("2026-W46")).toContainText("$24.11");
    await closeData(page);
    const rests = await viewData(page, title, "What the interactive estimate rests on", "What it rests on");
    await expect(rests("claude-haiku-5-5")).toContainText("no (n < 5)");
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
  const waste = card(page, "Waste: spend that achieved nothing");
  await expect(waste).toContainText("none has a backed cost");
  // the wasted share was never worked out: a hatched bar, not an empty one
  await expect(waste.getByRole("img", { name: "No session has a backed cost: the wasted share is unknown" })).toHaveClass(/unread/);
  await expect(waste).not.toContainText("$0");
  await expect(card(page, "Cost per successful outcome").getByText("$0", { exact: true })).toHaveCount(0); // no dollar axis: nothing was priced
  await expect(card(page, "Estimated cost of unpriced work")).toContainText("no agent has backed spend or an estimate");
  await expect(page.getByText("unknown: the spend ledger could not be read")).toBeVisible();
});

test.describe("pack savings", () => {
  test("sorts by a heading, kept in the address", async ({ page }) => {
    await page.goto("/ui/pack-savings");
    const first = card(page, "Per repo").locator("tbody tr").first();
    await expect(first).toContainText("forge");
    await page.getByRole("button", { name: /^Saving vs targeted/ }).press("Enter");
    // orchard has no saving figure: a missing figure sorts last, so the lowest real one leads.
    await expect(first).toContainText("lantern");
    await page.getByRole("button", { name: /^Bundle/ }).click();
    await expect(first).toContainText("harbour");
    await expect(page).toHaveURL(/sort=bundle_tokens/);
    await page.reload();
    await expect(first).toContainText("harbour");
    // a heading's info tip explains it without sorting by it
    await card(page, "Per repo").getByRole("button", { name: "About orientation" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^The agent instruction files/ })).toBeVisible();
    await expect(page).toHaveURL(/sort=bundle_tokens/);
  });

  test("the trend is a chart with its measurements behind it, and one pack's sizes are bars with their spread", async ({ page }) => {
    await page.goto("/ui/pack-savings");
    const trend = card(page, "Savings over time");
    await expect(trend.getByRole("img", { name: /^Pack token savings over time\. Latest: 60% vs targeted, 66% per session, 99% vs source/ })).toBeVisible();
    await expect(trend.locator("table")).toHaveCount(0);
    const history = await viewData(page, "Savings over time");
    await expect(page).toHaveURL(/\/ui\/pack-savings\?data=history$/);
    await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(9);
    await expect(history("12 Nov")).toContainText("48%");
    await closeData(page);
    const pack = card(page, "One pack: its brief against the file it cites");
    for (const s of ["210 tokens", "640 tokens", "4,100 tokens"]) await expect(pack).toContainText(s);
    await expect(pack.getByRole("img", { name: "Cited file against brief: 6.4× for the median pack, 2.9× to 12.8× for the middle half" })).toBeVisible();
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
    await expect(page.locator("main .grid .card h2").first()).toBeVisible();
    await page.waitForLoadState("networkidle");
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}

// beside the sidebar a card is narrower than the screen: its lists fold to one column by their own width
for (const width of [901, 960]) {
  test(`/ui/cost keeps its lists inside their cards at ${width}px, beside the sidebar`, async ({ page }) => {
    await page.setViewportSize({ width, height: 800 });
    await page.goto("/ui/cost");
    for (const [title, list] of [["Cost per successful outcome", ".eff"], ["Cheaper-model candidates", ".forest"]] as const) {
      const box = (await card(page, title).boundingBox())!;
      for (const row of await card(page, title).locator(`${list} .row:not(.head) > *`).all()) {
        const cell = (await row.boundingBox())!;
        expect(cell.x + cell.width, `${title} at ${width}px`).toBeLessThanOrEqual(box.x + box.width);
      }
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
  });
}

test("/ui/cost fits a phone with a wide table's window open", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  await page.goto("/ui/cost?data=efficiency");
  const box = (await page.getByRole("dialog", { name: "Cost per successful outcome" }).boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0);
  expect(box.x + box.width).toBeLessThanOrEqual(390);
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
});
