import type { Page } from "@playwright/test";
import { expect, fixture, rows, test } from "./mock";

const NOW = new Date("2026-01-10T12:00:00Z");
test.beforeEach(async ({ page }) => { await page.clock.setFixedTime(NOW); });

const PAGES = ["", "/flow", "/flow/earned", "/gates", "/harness-changes", "/comparisons", "/policy", "/policy/merge-grants", "/policy/tag-grants"]
  .map((p) => `/ui/trust${p}`);
const card = (page: Page, title: string) => page.locator("section.card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });
const FILE: Record<string, string> = {
  "/audit/trust/gates.json": "gates", "/audit/trust/units.json": "units", "/audit/trust/history.json": "history",
  "/audit/trust/tagging/state.json": "tagging-state", "/audit/trust/policy/rules.json": "policy-rules", "/audit/trust/policy/merge.json": "policy-merge",
};
const cells = (page: Page, table: string, row: number) => page.locator(`${table} tbody tr`).nth(row).locator("td");
/** The table behind a card's "View data" link, opened. */
const viewData = async (page: Page, title: string, link = "View data") => {
  await card(page, title).getByRole("button", { name: link, exact: true }).click();
  return page.getByRole("dialog");
};
const tip = (page: Page, name: string) => page.getByRole("button", { name, exact: true });

test("no page scrolls sideways on a phone, and each has its data", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  for (const path of PAGES) {
    await page.goto(path);
    await expect(page.locator(".trust :is(table, canvas, [role=img])").first(), path).toBeVisible(); // a table, or the picture that took its place
    await expect(page.locator(".trust .err"), path).toHaveCount(0);
    expect(await page.evaluate(() => document.documentElement.scrollWidth), path).toBeLessThanOrEqual(390);
  }
});

test("each page reads only its own data", async ({ page, api }) => {
  const reads: Record<string, string[]> = {
    "/ui/trust": ["/audit/trust/units.json", "/audit/trust/gates.json"],
    "/ui/trust/flow": ["/audit/trust/flow.json?range=week", "/audit/trust/units.json"],
    "/ui/trust/gates": ["/audit/trust/headline.json", "/audit/trust/gates.json", "/audit/trust/history.json", "/audit/trust/activity.json", "/audit/trust/evidence.json"],
    "/ui/trust/policy": ["/audit/trust/policy/rules.json"],
    "/ui/trust/policy/merge-grants": ["/audit/autonomy/grants.json", "/audit/trust/policy/merge.json"],
  };
  for (const [path, want] of Object.entries(reads)) {
    api.calls.length = 0;
    await page.goto(path);
    await expect(page.locator(".trust table").first()).toBeVisible();
    expect([...new Set(api.calls.map((c) => c.replace("GET ", "")))].sort(), path).toEqual(want.sort());
  }
});

test("numbers kept from an earlier visit say so when they can't be read again", async ({ page, api }) => {
  // Each page is left and come back to without a reload, so what it read the first time is still there.
  for (const [path, reads] of [
    ["/ui/trust", ["/audit/trust/gates.json", "/audit/trust/units.json"]],
    ["/ui/trust/gates", ["/audit/trust/gates.json", "/audit/trust/history.json"]],
    ["/ui/trust/policy/tag-grants", ["/audit/trust/tagging/state.json"]],
    ["/ui/trust/policy", ["/audit/trust/policy/rules.json"]],
    ["/ui/trust/policy/merge-grants", ["/audit/trust/policy/merge.json"]],
  ] as const) {
    await page.goto(path);
    await expect(page.locator(".trust table").first(), path).toBeVisible();
    await page.waitForLoadState("networkidle");
    await page.getByRole("navigation", { name: "Main" }).locator('a[href="/ui/runs"]').first().click();
    await expect(page).toHaveURL(/\/ui\/runs$/);
    await expect(page.locator(".trust")).toHaveCount(0);
    for (const r of reads) api.answer(r, { status: 500, json: { detail: "bad file" } });
    await page.goBack();
    await expect(page.locator(".trust").getByText("Could not refresh: 500 bad file"), path).toHaveCount(reads.length);
    await expect(page.locator(".trust table").first(), path).toBeVisible();
    for (const r of reads) api.answer(r, { json: fixture(`trust/${FILE[r]}.json`) });
  }
});

test.describe("flow", () => {
  const node = (page: Page, id: string) => page.locator(`[data-node="${id}"]`);

  test("shows each tier's packs, the agents with what sets their ranks apart, and who merges", async ({ page }) => {
    await page.goto("/ui/trust/flow");
    await expect(node(page, "tier:LOW")).toContainText("118 · 47%");
    await expect(node(page, "tier:LOW")).toContainText("212 open now");
    await expect(node(page, "agent:opus-demo")).toContainText("HIGH • pinned");
    await expect(node(page, "agent:opus-demo")).toContainText("LOW merge");
    await expect(node(page, "agent:sonnet-demo")).toContainText("LOW ◆ grant");
    await expect(node(page, "agent:sonnet-demo")).not.toContainText("MED");
    await expect(node(page, "agent:grok-demo")).toContainText("LOW ‖ suspended (fix-loop)");
    await expect(node(page, "agent:grok-demo")).toContainText("30 packs · 12%");
    await expect(node(page, "agent:grok-demo").locator("svg.logo")).toHaveCount(1);
    await expect(page.locator('[data-node^="merger:"]')).toHaveCount(0);
    await expect(page.locator(".flow-graph path.ribbon")).toHaveCount(6);
    await expect(rows(page)).toHaveCount(7);
    await expect(rows(page).nth(3)).toContainText("33: Server merges, by grant gr-20260108-aa01");
    await expect(page.getByText("Claimed nothing here in this window: fix-loop:gemini-demo.")).toBeVisible();
    // how a row's packs ended is one bar, with the counts in its label
    const grok = rows(page).filter({ has: page.getByRole("img", { name: "resolved 14, unverified 5, given back 3, closed without a fix 0, no result yet 2" }) });
    await expect(grok).toHaveCount(1);
    await expect(grok).toContainText("fix-loop:grok-demo");
    await expect(grok).toContainText("14 of 24 resolved");
    // the hover text lists the ends in the bar's order
    await expect(page.getByRole("img", { name: "resolved 15, unverified 0, given back 3, closed without a fix 5, no result yet 1" })).toHaveCount(1);
    await expect(page.getByTitle("15 resolved, 3 given back, 5 closed without a fix, 1 no result yet", { exact: true })).toHaveCount(1);
    await page.getByRole("button", { name: "About who would merge now" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "Who would merge a pull request for the pack" })).toBeVisible();
  });

  test("pointing at an agent dims what isn't its own and says how its packs ended", async ({ page }) => {
    await page.goto("/ui/trust/flow");
    await node(page, "agent:grok-demo").locator("rect").first().hover();
    await expect(page.locator(".flow-graph .lit path.ribbon")).toHaveCount(1);
    await expect(node(page, "tier:HIGH")).toHaveClass(/dim/);
    await expect(node(page, "agent:opus-demo")).toHaveClass(/dim/);
    await expect(page.locator(".flow-tip")).toContainText("LOW: 19 resolved, 5 unverified, 4 given back, 2 no result yet");
  });

  test("past nine agents the smallest fold into one, and the table still lists each", async ({ page, api }) => {
    const base = fixture<{ flows: { tier: string; agent: string; merger: string; packs: number }[]; results: object[] }>("trust/flow.json");
    const agents = Array.from({ length: 11 }, (_, i) => `fix-loop:demo-${i}`);
    api.answer("/audit/trust/flow.json", { json: { ...base,
      flows: agents.map((agent, i) => ({ tier: "LOW", agent, merger: "person", packs: 40 - i })),
      results: agents.map((agent) => ({ agent, tier: "LOW", resolved: 1, unverified: 0, wontfix: 0, returned: 0, none: 0 })) } });
    await page.goto("/ui/trust/flow");
    await expect(page.locator('[data-node^="agent:"]')).toHaveCount(9);
    await expect(node(page, "agent:*folded")).toContainText("3 other models");
    await expect(rows(page)).toHaveCount(11);
  });

  test("a rank opens the unit, and Back closes it", async ({ page }) => {
    await page.goto("/ui/trust/flow");
    await node(page, "agent:opus-demo").getByRole("link").click();
    await expect(page).toHaveURL(/open=claude-code%3Aopus-demo%2FMEDIUM/);
    await expect(page.getByRole("region", { name: "Agent in a tier" })).toContainText("harm run: 18 of 45");
    await page.goBack();
    await expect(page.getByRole("region", { name: "Agent in a tier" })).toHaveCount(0);
  });

  test("a table row opens where it is: the page doesn't jump to the graph", async ({ page }) => {
    await page.setViewportSize({ width: 1440, height: 500 });
    await page.goto("/ui/trust/flow");
    await rows(page).last().scrollIntoViewIfNeeded();
    await expect(node(page, "agent:opus-demo")).not.toBeInViewport();
    await rows(page).last().getByRole("link").click();
    await expect(page.getByRole("region", { name: "Agent in a tier" })).toBeVisible();
    await expect(rows(page).last()).toBeInViewport();
    await page.keyboard.press("Escape");
    await expect(rows(page).last().getByRole("link")).toBeFocused();
  });

  test("a repo keeps its own packs, in the address", async ({ page }) => {
    await page.goto("/ui/trust/flow");
    await page.getByLabel("Repo").selectOption("lantern");
    await expect(page).toHaveURL(/repo=lantern/);
    await expect(rows(page)).toHaveCount(2);
    await expect(node(page, "agent:grok-demo")).toContainText("4 packs · 31%");
  });

  test("the range is a preset in the address; a month and all time wait on a longer record", async ({ page }) => {
    await page.goto("/ui/trust/flow");
    const asked = page.waitForRequest((r) => r.url().includes("/audit/trust/flow.json") && r.url().includes("range=day"));
    await page.getByLabel("Range").selectOption("day");
    await asked;
    await expect(page).toHaveURL(/range=day/);
    await expect(page.getByText("Packs claimed in the last day, by model")).toBeVisible();
    await expect(page.getByRole("option", { name: /Last month/ })).toBeDisabled();
    await expect(page.getByRole("option", { name: /All time/ })).toBeDisabled();
  });

  test("when the units ranks fail the flow still shows its own ranks, and says so", async ({ page, api }) => {
    api.answer("/audit/trust/units.json", { status: 500, json: { detail: "bad file" } });
    await page.goto("/ui/trust/flow");
    await expect(page.getByText("Could not load the ranks: 500 bad file")).toBeVisible();
    await expect(node(page, "agent:opus-demo")).toContainText("128 packs · 51%");
    // units.json failed, so the flow's own ranks still mark the agent.
    await expect(node(page, "agent:opus-demo")).toContainText("merge");
  });
});

test.describe("ranks", () => {
  test("an address that names no unit says so and asks the server nothing", async ({ page, api }) => {
    await page.goto("/ui/trust?open=foo");
    await expect(page.getByText("No such unit.")).toBeVisible();
    expect(api.calls.filter((c) => c.includes("ranks.json"))).toEqual([]);
  });

  test("the page opens on what passes, who may merge and what holds the rest back", async ({ page }) => {
    await page.goto("/ui/trust");
    const top = page.getByRole("region", { name: "Where things stand" });
    await expect(top).toContainText("2 pass · 2 fail · 1 need data · 1 not built");
    await expect(top).toContainText("Merged agent PRs that are reverted stay rare suspends all merging");
    await expect(top).toContainText("claude-code:opus-demo/LOW, claude-code:sonnet-demo/LOW (by grant)");
    await expect(top).toContainText("5 fix-forwards waiting for a harm label (2 on verified PRs");
    await expect(rows(page)).toHaveCount(6);
    await expect(rows(page).nth(1)).toContainText("18 / 45 · 11 maturing");
    await expect(rows(page).nth(1)).toContainText("1.4%–9.2% vs 6%");
    await expect(rows(page).nth(1).getByRole("img", { name: "95% bounds 1.4% to 9.2% against the tolerance 6%" })).toBeVisible();
    await page.getByRole("button", { name: "About harm run" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "one harm restarts the count" })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "About where each agent stands" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "Merge needs a harm run of LOW 30, MEDIUM 45, HIGH 60" })).toBeVisible(); // the policy's numbers, from the API
    await expect(page.getByText("No history in any tier: fix-loop:gemini-demo")).toBeVisible();
  });

  test("a row opens the unit: why, what is left, what broke the run", async ({ page }) => {
    await page.goto("/ui/trust");
    await rows(page).nth(1).getByRole("link").click();
    const panel = page.getByRole("region", { name: "Agent in a tier" });
    await expect(panel.locator("ol.needs li")).toHaveCount(3);
    await expect(panel).toContainText("harm run: 18 of 45 mature verified PRs with no harm");
    await expect(panel).toContainText("fix-forward labelled harmful. The retry kept a lock across the wait. Labelled by Robin");
    await expect(panel).toContainText("~$0.75");
    await expect(panel.getByRole("link", { name: "harbour#61" })).toHaveAttribute("href", "https://github.com/acme/harbour/pull/61");
    await expect(panel.getByText("http://code.example/harbour/77")).toBeVisible();
    await expect(panel.locator('a[href^="http://code"]')).toHaveCount(0); // https only
    await expect(panel.locator("#unit-where .bars").first()).toBeVisible();
    await expect(panel.getByRole("link", { name: "Full page" })).toHaveCount(0);
    await page.keyboard.press("Escape");
    await expect(rows(page).nth(1).getByRole("link")).toBeFocused();
  });

  test("a failed read of the gates leaves the ranks on the page", async ({ page, api }) => {
    api.answer("/audit/trust/gates.json", { status: 500, json: { detail: "bad file" } });
    await page.goto("/ui/trust");
    await expect(page.getByText("Could not load the gates: 500 bad file")).toBeVisible();
    await expect(rows(page)).toHaveCount(6);
  });
});

test("an old section link leads to the part's own page", async ({ page }) => {
  const moved: [string, RegExp][] = [
    ["/ui/trust#tagging", /\/ui\/trust\/policy\/tag-grants#tag-grants-head$/], ["/ui/trust#gates", /\/ui\/trust\/gates#gates$/],
    ["/ui/trust#spendgain", /\/ui\/trust\/harness-changes#spendgain$/], ["/ui/trust#runtime-card", /\/ui\/trust\/gates#runtime$/],
    ["/ui/trust#prs", /\/ui\/prs\/agents#prs$/], ["/ui/trust#recur", /\/ui\/trust\/gates#recur$/], ["/ui/trust#actions", /\/ui\/agents\/tokens#actions$/], ["/ui/trust#comparisons", /\/ui\/trust\/comparisons#comparisons$/],
    ["/ui/trust/policy#tag-grants", /\/ui\/trust\/policy\/tag-grants#tag-grants$/], ["/ui/trust/policy#merge-form", /\/merge-grants#merge-line$/],
    ["/ui/trust/policy#units", /\/ui\/trust$/], ["/ui/trust/activity#flow", /\/ui\/findings\/trends#flow$/],
    ["/ui/trust/activity#prs", /\/ui\/prs\/agents#prs$/], ["/ui/trust/evidence#repos", /\/ui\/trust\/gates#repos$/],
    ["/ui/trust/tagging", /\/ui\/trust\/policy\/tag-grants$/], ["/ui/trust#unit-claude-code_opus-demo_LOW", /\/ui\/trust\?open=claude-code/],
  ];
  for (const [from, to] of moved) {
    await page.goto("about:blank");
    await page.goto(from);
    await expect(page, from).toHaveURL(to);
  }
  // the section is drawn after its data, then scrolled to
  for (const at of ["/gates#repos", "/gates#history", "/policy/tag-grants#tag-levels", "/policy/merge-grants#merge-line"]) {
    await page.goto(`/ui/trust${at}`);
    await expect(page.locator(at.slice(at.indexOf("#"))), at).toBeInViewport();
  }
});

test.describe("gates", () => {
  test("the numbers are the report's", async ({ page }) => {
    await page.goto("/ui/trust/gates");
    const kpi = page.locator("#kpis .kpi");
    await expect(kpi.locator(".value")).toHaveText(["3%", "5%", "3%", "66%"]);
    await expect(kpi.nth(0)).toContainText("4 of 118 resolutions in the last 30 days ran no tests");
    // the rest of the report is one tap away, behind the tile's info icon
    await expect(kpi.nth(0)).toContainText("Waived 8% in the same window · since the bar 6% · all-time 22% (211 of 960) · 14 unverified now");
    await expect(kpi.nth(2)).toContainText("3 of 96 merged fix PRs");
    await expect(kpi.nth(2)).toContainText("8 fixed forward · 71 past 7 days");
    await expect(kpi.nth(0).getByRole("img", { name: "All-time rate over the last 10 measurements: 30% to 21%" })).toBeVisible();
    await expect(kpi.nth(2).getByRole("img", { name: /^Agent PRs reverted over the last 8 measurements/ })).toBeVisible();
    await expect(page.locator("#exit")).toContainText("Epic done: not yet");
    await expect(page.locator("#exit")).toContainText("revert rate got worse: 1.2% to 3.1%");
    await expect(page.locator("#exit")).toContainText("pass 2fail 2need data 1not built 1");
    await expect(page.locator("#exit")).toContainText("and 1 informational, not counted in the bar"); // the seventh gate: the four counts leave it out
  });

  test("each gate draws the server's value, bounds, threshold and status, and nothing of its own", async ({ page, api }) => {
    await page.goto("/ui/trust/gates");
    const gate = (id: string) => page.locator(`#gates [data-gate="${id}"]`);
    await expect(page.locator("#gates .gate")).toHaveCount(7);
    await expect(gate("recurrence")).toHaveAttribute("data-status", "fail");
    await expect(gate("recurrence").locator(".reading")).toHaveText("5.4% 3.3%–8.4% · needs ≤ 5%");
    await expect(gate("recurrence").getByRole("img", { name: "5.4%, bounds 3.3%–8.4%; needs ≤ 5%; fail" })).toBeVisible();
    await expect(gate("recurrence").locator(".state")).toHaveText(/^fail.*240 \/ min 20$/);
    await expect(gate("recurrence")).toContainText("recurrence #61");
    await expect(gate("reverted_prs").locator(".state")).toContainText("suspends all");
    await expect(gate("lint_only_window").locator(".state")).not.toContainText("suspends all");
    await expect(gate("open_backlog").locator(".reading")).toHaveText("12 · needs ≤ 40");
    await expect(gate("open_backlog").locator(".state")).toHaveText(/^needs data info only.*12 \/ min 20$/);
    await expect(gate("live_checks").locator(".bullet .value")).toHaveCount(0); // nothing measured: a threshold and no dot
    await expect(gate("live_checks").getByRole("img", { name: "No value yet; needs ≥ 90%; not built" })).toBeVisible();
    await expect(gate("repro_fidelity").getByRole("img", { name: "Sample 15, minimum 50" })).toBeVisible();
    await tip(page, "About exact bounds").click();
    await expect(page.getByRole("tooltip").filter({ hasText: "Exact bounds on the true rate" })).toBeVisible();
    await page.keyboard.press("Escape");
    const data = await viewData(page, "Reliability gates");
    await expect(data.locator("tbody tr")).toHaveCount(7);
    expect((await data.boundingBox())?.width).toBeGreaterThan(600); // the data window's own width, not the revoke box's
    await expect(data.locator("tbody tr").nth(1).locator("td")).toHaveText(["recurrence", /whose issue comes back/, "fail", "5.4%", "3.3%", "8.4%", "≤", "5%", "240", "20", "no", "no", "recurrence #61", /may still be under/]);
    await page.keyboard.press("Escape");
    await expect(data).toBeHidden();
    await expect(page).not.toHaveURL(/data=/); // closing goes Back: wait for it before loading again
    // The colour and the word are the server's status, whatever the numbers say: a value past its threshold that the
    // server calls a pass is drawn as a pass.
    const gates = fixture<{ gates: { id: string }[] }>("trust/gates.json");
    api.answer("/audit/trust/gates.json", { json: { ...gates, gates: gates.gates.map((g) => (g.id === "recurrence" ? { ...g, status: "pass" } : g)) } });
    await page.goto("/ui/trust/gates");
    await expect(gate("recurrence")).toHaveAttribute("data-status", "pass");
    await expect(gate("recurrence").getByRole("img", { name: "5.4%, bounds 3.3%–8.4%; needs ≤ 5%; pass" })).toBeVisible();
  });

  test("the rates over time are a chart, with each measurement behind View data", async ({ page }) => {
    await page.goto("/ui/trust/gates");
    await expect(card(page, "Over time").getByRole("img", { name: /^Agent trust rates over time\. Latest: Resolved on lint alone 21%, Regressed after a fix 5%, Disputed 9%, Agent PRs reverted 3%/ })).toBeVisible();
    await expect(card(page, "Open finding packs").getByRole("img", { name: /^Open finding packs over time, 228 to 210/ })).toBeVisible();
    const data = await viewData(page, "Over time");
    await expect(page).toHaveURL(/\?data=history$/);
    await expect(data.locator("tbody tr")).toHaveCount(10);
    await expect(data.locator("tbody tr").first().locator("td").first()).toContainText("10 Jan 2026");
    await expect(data.locator("tbody tr").first().locator("td").last()).toHaveText("210");
    await page.keyboard.press("Escape");
    await expect(data).toBeHidden();
  });

  test("a failed history read leaves the report on the page", async ({ page, api }) => {
    api.answer("/audit/trust/history.json", { status: 500, json: { detail: "disk" } });
    await page.goto("/ui/trust/gates");
    await expect(card(page, "Over time")).toContainText("Could not load this: 500 disk");
    await expect(page.locator("#kpis .kpi")).toHaveCount(4);
    await expect(page.locator("#gates .gate")).toHaveCount(7);
  });

  test("with nothing measured yet the page says what to run", async ({ page, api }) => {
    api.answer("/audit/trust/headline.json", { status: 404, json: { detail: "No trust metrics yet: run `ai-audit trust`." } });
    const gates = fixture<{ gates: object[] }>("trust/gates.json");
    api.answer("/audit/trust/gates.json", { json: { ...gates, evaluated_at: null, summary: null, exit: null, gates: gates.gates.map((g) => ({ ...g, status: null, value: null, n: null, interval: null })) } });
    await page.goto("/ui/trust/gates");
    await expect(page.locator("#kpis")).toHaveText("No trust metrics yet: run `ai-audit trust`.");
    await expect(page.locator("#exit")).toContainText("Not evaluated yet");
    await expect(page.locator("#gates .gate").first()).toContainText("not evaluated");
    await expect(page.locator("#gates .gate").first().getByRole("img", { name: "No value yet; needs ≤ 5%; not evaluated" })).toBeVisible();
  });
});

test.describe("harness changes", () => {
  test("pages, filters and opens a change; the address holds all three", async ({ page, api }) => {
    await page.goto("/ui/trust/harness-changes");
    await expect(rows(page)).toHaveCount(25);
    await expect(page.locator("#spendgain")).toContainText("as expected 6no change 5contrary 5insufficient 5waiting 11");
    await expect(page.locator("#spendgain")).toContainText("8 with spend unknown");
    await page.getByRole("button", { name: "Next page" }).click();
    await expect(page).toHaveURL(/offset=25/);
    await expect(rows(page)).toHaveCount(7);
    const second = await rows(page).first().getByRole("link").getAttribute("href"); // Ctrl-click opens it in a tab of its own
    expect(second).toMatch(/\?offset=25&open=/);
    await page.getByRole("combobox", { name: "Verdict" }).selectOption("contrary");
    await expect(page).toHaveURL(/\?state=contrary$/);
    await expect(rows(page)).toHaveCount(5);
    expect(api.calls.at(-1)).toContain("state=contrary&limit=25");
    await rows(page).first().getByRole("link").click();
    const panel = page.getByRole("region", { name: "Harness change" });
    await expect(panel).toContainText("expected falls (lower is better)");
    await expect(panel).toContainText("+0.03");
  });

  test("a reading below zero is drawn below the one at zero, not on it", async ({ page, api }) => {
    type Change = { before: { value: number }; latest: { after: { value: number } } | null };
    const all = fixture<{ changes: Change[] }>("trust/harness-changes.json");
    const changes = all.changes.map((c, i) => (i === 1 && c.latest ? { ...c, before: { ...c.before, value: 0 }, latest: { ...c.latest, after: { ...c.latest.after, value: -18 } } } : c));
    api.answer("/audit/trust/harness-changes.json", { json: { ...all, changes } });
    await page.goto("/ui/trust/harness-changes");
    const left = (mark: string) => rows(page).nth(1).locator(`.dumbbell .${mark}`).evaluate((e) => parseFloat((e as HTMLElement).style.left));
    expect(await left("before")).toBe(100); // zero is the top of this scale
    expect(await left("after")).toBeLessThan(50);
  });

  test("an unknown spend is never $0, and too small a sample is never a gain", async ({ page }) => {
    await page.goto("/ui/trust/harness-changes");
    await expect(rows(page).nth(3).locator("td").nth(5)).toHaveText("unknown");
    await expect(rows(page).nth(2)).toContainText("-0.06 (insufficient, not a gain)");
    await expect(rows(page).nth(1).locator("td").nth(6)).toHaveText("$31.25");
    await expect(rows(page).nth(0)).toContainText("40 resolutions since it, after 2026-01-20, by 2026-03-01");
  });

  test("a row draws before and after in the server's verdict, and the numbers are behind View data", async ({ page }) => {
    await page.goto("/ui/trust/harness-changes");
    await expect(rows(page).nth(0).getByRole("img", { name: "Before 12%, not observed yet; lower is better; waiting" })).toBeVisible();
    await expect(rows(page).nth(0).locator(".dumbbell .after")).toHaveCount(0);
    await expect(rows(page).nth(1).getByRole("img", { name: "Before 12%, after 8%; lower is better; as expected" })).toBeVisible();
    await expect(rows(page).nth(3).getByRole("img", { name: "Before 12%, after 15%; lower is better; contrary" })).toBeVisible();
    await expect(rows(page).nth(1).locator(".reading")).toHaveText("12% n=80 → 8% n=75");
    const left = (row: number, mark: string) => rows(page).nth(row).locator(`.dumbbell .${mark}`).evaluate((e) => parseFloat((e as HTMLElement).style.left));
    expect(await left(1, "after")).toBeLessThan(await left(1, "before"));
    await expect(rows(page).nth(1).locator(".dumbbell")).toHaveClass(/down/); // the arrowhead: lower is better
    await page.getByRole("button", { name: "About verdict" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "What the metric did after the change" })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "View data" }).click();
    const data = page.getByRole("dialog");
    await expect(data).toContainText("Only the 25 of 32 changes loaded on this page");
    await expect(data.locator("tbody tr")).toHaveCount(25);
    await expect(data.locator("tbody tr").nth(1).locator("td")).toHaveText(["hc-20260109-000001", "Refuse a patch that edits its own test only", "guard", "2026-01-09", "as expected", "gate:recurrence", "lower", "12%", "80", "8%", "75", "-0.03", "-0.04", /./, "$1.75", "$31.25"]);
  });
});

test("the gates count each cause, and link the packs behind it", async ({ page, api }) => {
  await page.goto("/ui/trust/gates");
  const title = "Why packs end unverified or waived";
  await expect(card(page, title).getByRole("img", { name: /^Packs per cause, unverified against waived: validator environment 8 and 3; not testable by design 0 and 7/ })).toBeVisible();
  let data = await viewData(page, title);
  await expect(data.locator("tbody tr").first().locator("td")).toHaveText(["validator environment", "8", "3", "—", "—", /\+3$/]);
  await expect(data.locator("tbody a").first()).toHaveAttribute("href", /^\/ui\/packs\/pack-forge-/);
  await page.keyboard.press("Escape");
  data = await viewData(page, title, "By repo");
  await expect(data.locator("tbody tr")).toHaveCount(3);
  await expect(data.locator("tbody tr").first().locator("td")).toHaveText(["forge", "6", "4", "0", "0"]);
  await page.keyboard.press("Escape");
  await expect(page.getByText("Precision: insufficient (12 of 50 hand labels)")).toBeVisible();
  await expect(page.locator("#fidelity")).toContainText("exercises the bug 12");
  await expect(page.locator("#fidelity").getByRole("img", { name: "15 of 50 hand labels" })).toBeVisible();
  await expect(card(page, "Runtime-unchecked resolutions")).toContainText("Showing the newest 7.");
  await expect(card(page, "Runtime-unchecked resolutions").locator(".bars")).toContainText("lantern6");
  await expect(page.locator("#runtime tbody tr")).toHaveCount(7);
  await expect(cells(page, "#repos", 0)).toHaveText(["forge", "410", "18%", "120", "5", "9", "71%"]);
  await tip(page, "About lint-only").hover();
  await expect(page.getByRole("tooltip").filter({ hasText: "closed on a lint pass alone" }).last()).toBeVisible();
  // the report leaves the per-cause precision out until there are labels
  const ev = fixture<{ causes: object }>("trust/evidence.json");
  api.answer("/audit/trust/evidence.json", { json: { ...ev, causes: { ...ev.causes, precision: { n: 0, min_sample: 50, status: "insufficient" } } } });
  await page.reload();
  data = await viewData(page, title);
  await expect(data.locator("tbody tr").first().locator("td").first()).toHaveText("validator environment");
});

test("the gates list the packs that came back, a page at a time", async ({ page }) => {
  await page.goto("/ui/trust/gates");
  await expect(page.locator("#recur tbody tr")).toHaveCount(10);
  await expect(page.locator("#recur-summary")).toContainText("regressed 12disputed 22"); // all 34 listed, not the page of 10
  await expect(page.locator("#recur-summary .bars")).toContainText("forge17");
  await card(page, "Packs that came back").getByRole("button", { name: "Next page" }).click();
  await expect(page).toHaveURL(/\?back=10$/);
  await expect(card(page, "Packs that came back")).toContainText("11–20 of 34");
});

test("a capped list of packs that came back draws no shape of its own", async ({ page, api }) => {
  const all = fixture<{ recurrences: object[] }>("trust/activity.json");
  api.answer("/audit/trust/activity.json", { json: { ...all, recurrences_total: 592 } }); // the list is the first 34 the server walked
  await page.goto("/ui/trust/gates");
  await expect(page.locator("#recur tbody tr")).toHaveCount(10);
  await expect(card(page, "Packs that came back")).toContainText("Listed: 34 of 592.");
  await expect(page.locator("#recur-summary")).toHaveCount(0);
});

test("comparisons name no winner, and look a pack up", async ({ page, api }) => {
  await page.goto("/ui/trust/comparisons");
  await expect(page.getByText("A comparison informs a person: no rank moves on it, and no row names a winner.")).toBeVisible();
  await expect(page.getByText("12% [-5%..28%]")).toBeVisible();
  const low = page.locator("section.card").filter({ hasText: "low-winter" }).first();
  await expect(low.getByRole("img", { name: /^Resolve rate per arm with its interval: claude-code:opus-demo 75% of 44, fix-loop:grok-demo 63% of 38/ })).toBeVisible();
  await expect(low.getByRole("img", { name: /^Attempted packs by outcome: claude-code:opus-demo 33 resolved, 2 wontfix, 1 resolved, not credited, 3 unverified, 0 no verdict, 1 error/ })).toBeVisible();
  await expect(low.getByRole("img", { name: "Gap 12%, interval -5% to 28%; the sample could show a gap of about 24%" })).toBeVisible();
  await expect(low.locator(".pair")).toContainText("no gap shows");
  await expect(low.locator(".bars")).toContainText("$0.38 · $12.50 in all");
  await page.getByRole("button", { name: "About detectable gap" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "The smallest gap the current sample could show" })).toBeVisible();
  await page.keyboard.press("Escape");
  await low.getByRole("button", { name: "View data" }).click();
  await expect(page).toHaveURL(/\?data=arms-low-winter$/);
  const arms = page.getByRole("dialog");
  await expect(arms.locator("tbody tr")).toHaveCount(2);
  await expect(arms.locator("tbody tr").nth(1)).toContainText("night budget spent: 6 packs, 4 runs");
  await expect(arms.locator("tbody tr").first()).toContainText("11 PRs (7 mature): 0 reverted, 1 harmful, 1 awaiting a label, 2 came back");
  await page.keyboard.press("Escape");
  await page.getByLabel("Pack id").fill("pack-forge-0123456789");
  await page.getByRole("button", { name: "Look it up" }).click();
  await expect(page).toHaveURL(/\?pack=pack-forge-0123456789$/);
  await expect(page.getByText("The pack loop now: claude-code:opus-demo")).toBeVisible();
  api.answer("/audit/trust/comparisons/assign", { status: 404, json: { detail: "no pack 'x' in the pack index" } });
  await page.getByLabel("Pack id").fill("x");
  await page.getByRole("button", { name: "Look it up" }).click();
  await expect(page.getByText("no pack 'x' in the pack index")).toBeVisible();
});

test("with task routing on, only fixed samples run and the loop's own route is where a pack falls", async ({ page, api }) => {
  const d = fixture<{ comparisons: object[] }>("trust/comparisons.json");
  const [low] = d.comparisons;
  api.answer("/audit/trust/comparisons.json", { json: { ...d, task_routing: true, comparisons: [
    { ...low, name: "low-sample", in_use: true }, { ...low, in_use: false }] } });
  const arm = fixture<{ loop_route: object }>("trust/pack-arm.json");
  const route = { model: "luna-demo", agent: "fix-loop:luna-demo", tier: "regular_share", why: "LOW, regular_share (12.50/100): fix-loop:luna-demo", comparison: null };
  api.answer("/audit/trust/comparisons/assign", { json: { ...arm, task_routing: true, comparison: null, agent: route.agent, model: route.model, loop_route: route } });
  await page.goto("/ui/trust/comparisons?pack=pack-forge-0123456789");
  const cards = page.locator("section.card");
  await expect(cards.filter({ hasText: "low-winter" }).first()).toContainText("not in use since task routing");
  await expect(cards.filter({ hasText: "low-sample" }).first()).not.toContainText("not in use");
  await expect(page.getByText("Task routing is on")).toBeVisible();
  const fall = page.locator(".detail[role=status]");
  await expect(fall).toContainText("fix-loop:luna-demo (LOW, regular_share (12.50/100)");
  await expect(fall).not.toContainText("The pack loop now");
});

test("the policy names every rule's source and sends grants to their pages", async ({ page }) => {
  await page.goto("/ui/trust/policy");
  for (const id of ["defines", "earned", "unlocks", "models", "overrides"]) await expect(page.locator(`#${id}`)).toBeVisible();
  await expect(page.locator("#suspensions")).toContainText("lantern/race/fix-loop:grok-demo");
  await page.getByRole("button", { name: "About t", exact: true }).click(); // the tolerance column, which is headed only "T"
  await expect(page.getByRole("tooltip").filter({ hasText: "The came-back rate a tier accepts." })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByText("Every autonomy setting (4)").click();
  await expect(cells(page, "#settings", 1)).toHaveText(["earn", "LOW: 30, MEDIUM: 45, HIGH: 60", "the harm run merge needs", "config/autonomy.yaml"]);
  await page.locator("#overrides").getByRole("link", { name: "Merge grants" }).click();
  await expect(page).toHaveURL(/\/ui\/trust\/policy\/merge-grants$/);
});

const REASON = "a steady record of small fixes";
const GRANT = fixture<{ grants: Record<string, unknown>[] }>("trust/grants.json").grants[0];

test.describe("merge grants", () => {
  const fill = async (page: Page) => {
    const form = page.getByRole("form", { name: "Grant merge" });
    await form.getByLabel("Agent").fill("claude-code:opus-demo");
    await form.getByLabel("Repos").fill("forge, harbour,");
    await form.getByLabel("Tier up to").selectOption("LOW");
    await form.getByLabel("Given by").fill("Robin");
    await form.getByLabel(/^Reason/).fill(REASON);
    return form;
  };

  test("says who merges what", async ({ page }) => {
    await page.goto("/ui/trust/policy/merge-grants");
    for (const said of ["Nothing on this page merges a PR.", "A grant merges nothing by itself", "To merge now, merge the PR on GitHub yourself.",
      "After a grant, nothing merges until the agent asks.", "A person's credential only (the shared token or an admin JWT): every agent token is refused, admin included."]) {
      await expect(page.getByText(said)).toBeVisible();
    }
    await expect(page.getByText("in 4 d")).toHaveAttribute("title", "2026-01-15T09:00:00+00:00");
    await expect(page.getByRole("button", { name: /^merge/i })).toHaveCount(0);
    await page.getByRole("button", { name: "About tier up to" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "The highest risk tier the grant covers." })).toBeVisible();
  });

  test("a grant sends what the form says, once, and reads the list again", async ({ page, api }) => {
    await page.goto("/ui/trust/policy/merge-grants");
    const form = await fill(page);
    api.answer("/audit/autonomy/grants", { json: { ...GRANT, id: "gr-new", expires: "2026-01-17T12:00:00.000Z" } });
    api.calls.length = 0;
    await form.getByRole("button", { name: "Grant" }).evaluate((b: HTMLButtonElement) => { b.click(); b.click(); });
    await expect(form.getByRole("status").first()).toHaveText("Granted gr-new until 2026-01-17T12:00:00.000Z");
    expect(api.sent).toEqual([{ agent: "claude-code:opus-demo", repos: ["forge", "harbour"], tier_ceiling: "LOW", reason: REASON, by: "Robin", expires: "2026-01-17T12:00:00.000Z" }]);
    await expect.poll(() => api.calls).toEqual(["POST /audit/autonomy/grants", "GET /audit/autonomy/grants.json"]);
  });

  test("without a credential it asks for one, and a refusal is shown", async ({ page, api }) => {
    await page.goto("/ui/trust/policy/merge-grants");
    const form = await fill(page);
    api.answer("/audit/autonomy/grants", { status: 401, json: { detail: "no" } });
    await form.getByRole("button", { name: "Grant" }).click();
    await page.getByRole("dialog", { name: "Sign in for actions" }).getByRole("button", { name: "Cancel" }).click();
    await expect(form.getByRole("status").first()).toHaveText("Not granted: cancelled: no token given");
    api.answer("/audit/autonomy/grants", { status: 403, json: { detail: "an agent token may not grant" } });
    await form.getByRole("button", { name: "Grant" }).click();
    await expect(form.getByRole("status").first()).toHaveText("Not granted: 403 an agent token may not grant");
  });

  test("a revocation needs a reason and a name", async ({ page, api }) => {
    await page.goto("/ui/trust/policy/merge-grants");
    await page.getByRole("button", { name: "Revoke gr-20260108-aa01" }).click();
    const ask = page.getByRole("dialog", { name: "Revoke gr-20260108-aa01?" });
    await ask.getByLabel(/^Why/).fill("too short");
    await ask.getByLabel("Your name").fill("Robin");
    await ask.getByRole("button", { name: "Revoke" }).click();
    expect(api.sent).toEqual([]); // the browser holds it back: 20 characters
    await ask.getByLabel(/^Why/).fill("its last two fixes were reverted");
    api.answer("/audit/autonomy/grants/gr-20260108-aa01/revoke", { status: 409, json: { detail: "already revoked" } });
    await ask.getByRole("button", { name: "Revoke" }).click();
    await expect(ask.getByRole("alert")).toHaveText("Not revoked: 409 already revoked");
    api.answer("/audit/autonomy/grants/gr-20260108-aa01/revoke", { json: { action: "revoke", id: "rv-1" } });
    await ask.getByRole("button", { name: "Revoke" }).click();
    await expect(ask).toBeHidden();
    expect(api.sent.at(-1)).toEqual({ reason: "its last two fixes were reverted", by: "Robin" });
    await expect(page.getByText("Revoked gr-20260108-aa01")).toBeVisible();
  });

  test("a revoke box the browser closed can be opened again", async ({ page }) => {
    await page.goto("/ui/trust/policy/merge-grants");
    const ask = page.getByRole("dialog", { name: "Revoke gr-20260108-aa01?" });
    await page.getByRole("button", { name: "Revoke gr-20260108-aa01" }).click();
    await ask.evaluate((d: HTMLDialogElement) => d.close()); // what a second Esc does, whatever the page holds back
    await expect(ask).toBeHidden();
    await page.getByRole("button", { name: "Revoke gr-20260108-aa01" }).click();
    await expect(ask).toBeVisible();
  });

  test("the copied lines carry the form's values and a token's name", async ({ page }) => {
    await page.goto("/ui/trust/policy/merge-grants");
    const line = page.getByLabel("The agent's merge line");
    await expect(line).toHaveValue(/-d '\{"repo":"<repo>","pr":0\}'$/);
    const form = page.locator("#merge-line");
    await form.getByLabel("Repo").fill("forge");
    await form.getByLabel("PR").fill("12");
    await expect(line).toHaveValue(`curl -s -X POST "$AI_AUDIT_PUBLIC_BASE_URL/audit/autonomy/merge" -H 'Content-Type: application/json' -H "X-API-Token: $AI_AUDIT_AGENT_TOKEN" -H "X-Audit-Agent: <your listed agent id>" -d '{"repo":"forge","pr":12}'`);
    await page.getByRole("button", { name: "Copy the agent's line" }).click();
    await expect(form.getByRole("status")).toHaveText("Copied");
    await fill(page);
    await page.getByLabel("Expires in (days)").fill("99999999999"); // past any date: the page must survive it
    await page.getByLabel("Expires in (days)").fill("7");
    await page.getByText("Same request, as a line for a shell").click();
    await expect(page.getByLabel("The same grant as a request")).toHaveValue(/"repos":\["forge","harbour"\],"tier_ceiling":"LOW".*"expires":"2026-01-17T12:00:00.000Z"\}' "http:\/\/127\.0\.0\.1:\d+\/audit\/autonomy\/grants"$/);
  });
});

test.describe("tag grants", () => {
  test("shows each level's answer, and why not", async ({ page }) => {
    await page.goto("/ui/trust/policy/tag-grants");
    const next = page.locator("#tag-next");
    await expect(next).toContainText("nightly-2026-01-10 on 89abcdef0123");
    await expect(next).toContainText("aged: no nightly is 2 nights old yet");
    await expect(next).toContainText("Not checked, tag_protection: the read token can't see the repo's rules");
    await expect(next).toContainText("release not granted");
    await expect(page.locator("#tag-nightly")).toContainText("forge rc refused (aged, no_harm)");
  });

  test("the rest is there when the slow answer fails, and without a grant it isn't asked", async ({ page, api }) => {
    api.answer("/audit/trust/tagging.json", { status: 502, json: { detail: "GitHub timed out" } });
    await page.goto("/ui/trust/policy/tag-grants");
    await expect(page.locator("#tag-next")).toContainText("Could not load this: 502 GitHub timed out");
    await expect(page.locator("#tag-levels tbody tr")).toHaveCount(3);
    api.answer("/audit/trust/tagging/state.json", { json: { ...fixture<object>("trust/tagging-state.json"), grants: [], recent: [], nightly: null } });
    api.calls.length = 0;
    await page.reload();
    await expect(page.getByText("Nothing to ask: no repo has a live tag grant.")).toBeVisible();
    await expect(page.getByText("The server hasn't made a tag yet.")).toBeVisible();
    expect(api.calls.filter((c) => c.endsWith("/tagging.json"))).toEqual([]);
  });

  test("the tags made and the next tag show when the grants' policy can't be read", async ({ page, api }) => {
    api.answer("/audit/trust/policy/tag.json", { status: 500, json: { detail: "bad file" } });
    await page.goto("/ui/trust/policy/tag-grants");
    await expect(page.locator("#tag-next")).toContainText("nightly-2026-01-10 on 89abcdef0123");
    await expect(page.locator("#tag-levels tbody tr")).toHaveCount(3);
  });

  test("a link to the levels scrolls there when the grants' policy can't be read", async ({ page, api }) => {
    api.answer("/audit/trust/policy/tag.json", { status: 500, json: { detail: "bad file" } });
    await page.setViewportSize({ width: 1280, height: 400 });
    await page.goto("/ui/trust/policy/tag-grants#tag-levels");
    await expect(page.locator("#tag-levels")).toBeInViewport();
  });

  test("the policy arriving after the next tag doesn't ask the tag route again", async ({ page, api }) => {
    let release = () => {};
    const held = new Promise<void>((r) => { release = r; });
    await page.route("**/audit/trust/policy/tag.json", async (route) => { await held; await route.fallback(); });
    await page.goto("/ui/trust/policy/tag-grants");
    await expect(page.locator("#tag-next")).toContainText("nightly-2026-01-10 on 89abcdef0123");
    release();
    await expect(page.locator("#tag-grants")).toBeVisible();
    await expect(page.locator("#tag-next")).toContainText("nightly-2026-01-10 on 89abcdef0123");
    expect(api.calls.filter((c) => c.endsWith("/tagging.json"))).toHaveLength(1);
  });

  test("a grant made here asks the tag route again", async ({ page, api }) => {
    await page.goto("/ui/trust/policy/tag-grants");
    await expect(page.locator("#tag-next")).toContainText("nightly-2026-01-10 on 89abcdef0123");
    const state = fixture<{ grants: object[] }>("trust/tagging-state.json");
    api.answer("/audit/trust/tagging/state.json", { json: { ...state, grants: [...state.grants, { ...state.grants[0], id: "tg-new", repo: "harbour" }] } });
    api.answer("/audit/autonomy/tag-grants", { json: { id: "tg-new", expires: "2026-01-13T12:00:00.000Z" } });
    api.calls.length = 0;
    const form = page.getByRole("form", { name: "Grant a tag level" });
    await form.getByLabel("Repo").fill("harbour");
    await form.getByLabel("Up to").selectOption("rc");
    await form.getByLabel("Expires in (days)").fill("3");
    await form.getByLabel("Given by").fill("Robin");
    await form.getByLabel(/^Reason/).fill(REASON);
    await form.getByRole("button", { name: "Grant" }).click();
    await expect.poll(() => api.calls.filter((c) => c.endsWith("/tagging.json"))).toHaveLength(1);
  });

  test("the grants show while the route's answer is awaited, and if it fails", async ({ page, api }) => {
    api.answer("/audit/autonomy/tag-grants.json", { status: 502, json: { detail: "GitHub timed out" } });
    await page.goto("/ui/trust/policy/tag-grants");
    await expect(page.getByText("Nothing on this page tags a repo.")).toBeVisible();
    await expect(page.locator("#tag-grants")).toContainText("Could not ask: 502 GitHub timed out");
    await expect(page.getByRole("button", { name: "Revoke tg-20260105-b1" })).toBeEnabled();
    await expect(page.locator("#tag-conditions tbody tr")).toHaveCount(2);
  });

  test("grants a level, revokes it, and builds the line that asks", async ({ page, api }) => {
    await page.goto("/ui/trust/policy/tag-grants");
    await expect(page.locator("#tag-grants")).toContainText("Would not tag rc: the oldest untagged nightly is 1 night old");
    const form = page.getByRole("form", { name: "Grant a tag level" });
    await form.getByLabel("Repo").fill("harbour");
    await form.getByLabel("Up to").selectOption("rc");
    await form.getByLabel("Expires in (days)").fill("3");
    await form.getByLabel("Given by").fill("Robin");
    await form.getByLabel(/^Reason/).fill(REASON);
    api.answer("/audit/autonomy/tag-grants", { json: { id: "tg-new", expires: "2026-01-13T12:00:00.000Z" } });
    await form.getByRole("button", { name: "Grant" }).click();
    await expect(form.getByRole("status").first()).toHaveText("Granted tg-new until 2026-01-13T12:00:00.000Z");
    api.answer("/audit/autonomy/tag-grants/tg-20260105-b1/revoke", { json: { action: "revoke", id: "rv-2" } });
    await page.getByRole("button", { name: "Revoke tg-20260105-b1" }).click();
    const ask = page.getByRole("dialog", { name: "Revoke tg-20260105-b1?" });
    await ask.getByLabel(/^Why/).fill("the release is out already");
    await ask.getByLabel("Your name").fill("Robin");
    await ask.getByRole("button", { name: "Revoke" }).click();
    await expect(ask).toBeHidden();
    expect(api.sent).toEqual([{ repo: "harbour", level: "rc", reason: REASON, by: "Robin", expires: "2026-01-13T12:00:00.000Z" },
      { reason: "the release is out already", by: "Robin" }]);
    await page.locator("#tag-line").getByLabel("Repo").fill("forge");
    await page.locator("#tag-line").getByLabel("Level").selectOption("release");
    await expect(page.getByLabel("The tag line")).toHaveValue(/\/audit\/autonomy\/tag" .*-d '\{"repo":"forge","level":"release"\}'$/);
  });
});

test.describe("earned", () => {
  test("separates trust earned on merged PRs from the packs claimed, per tier", async ({ page }) => {
    await page.goto("/ui/trust/flow/earned");
    await expect(page.getByText("Work claimed is not trust earned")).toBeVisible();
    await expect(page.locator(".earned-tier")).toHaveCount(2);
    const opus = page.locator('[data-unit="claude-code:opus-demo/HIGH"]');
    await expect(opus).toContainText("69 of 150 clean · 33 maturing");
    await expect(page.getByText("a short range of claims against every merged PR")).toBeVisible();
    await expect(opus.locator("svg.logo")).toHaveCount(1);
    await expect(page.locator('[data-unit="fix-loop:grok-demo/LOW"]')).toContainText("1 harm");
    await expect(page.locator("table")).toHaveCount(0); // the bars say it; the table is behind the link
    await page.getByRole("button", { name: "About unproven" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "It is shown and never counted." })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.locator("#earned-rows").getByRole("button", { name: "View data" }).click();
    const data = page.getByRole("dialog");
    await expect(data.locator("tbody tr")).toHaveCount(5);
    await expect(data.locator("thead th")).toHaveText([/^Agent/, /^Tier/, /^Rank/, /^Merged PRs/, /^Clean run/, /^Run asked/, /^Merged in last 7 days \(maturing\)/, /^Unproven/, /^Before last harm/, /^Harmful/]);
    await page.keyboard.press("Escape");
    await expect(page.getByText("Not drawn: 12 merged PRs")).toBeVisible();
  });
});
