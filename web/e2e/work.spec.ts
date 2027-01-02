import { expect, fixture, rows, test } from "./mock";

type Queue = { repo: string; rows: { id: string; status: string; repo: string; title: string }[]; next_up: string[]; next_up_repos: Record<string, string>; open: number; total: number };
const FORGE = fixture<Queue>("work/queue-forge.json");
const EVERY = fixture<Queue>("work/queue.json");
const panelOf = (page: import("@playwright/test").Page) => page.getByRole("region", { name: "Pack", exact: true });
const saved = (id: string, status: string) => ({
  json: { id, status, status_note: "", status_updated_at: "2026-01-10T06:00:00+00:00", draft_pr_url: null, attribution: { agent: "" } },
});

test("with no repo picked, every repo's packs are listed, each with its repo", async ({ page }) => {
  await page.goto("/ui/work");
  await expect(rows(page)).toHaveCount(EVERY.rows.length);
  await expect(page.getByText(`${EVERY.total} packs in every repo match`)).toBeVisible();
  const harbour = EVERY.rows.find((r) => r.repo === "harbour");
  await expect(rows(page).filter({ hasText: harbour?.id ?? "" })).toContainText(`harbour · ${harbour?.id}`);
  await page.getByLabel(/^Repo/).selectOption("harbour");
  await expect(page).toHaveURL(/repo=harbour/);
  await expect(rows(page)).toHaveCount(fixture<Queue>("work/queue-harbour.json").rows.length);
});

test("two tabs on different repos leave each other's kept repo alone", async ({ page, context }) => {
  // Each kept-repo change is heard by the other tab: answering it with a write of its own never ends, and freezes both.
  await context.addInitScript(() => {
    window.addEventListener("storage", (e) => { if (e.key === "work-repo") document.documentElement.dataset.heard = String(Number(document.documentElement.dataset.heard ?? 0) + 1); });
  });
  await page.goto("/ui/work?repo=forge");
  await expect(rows(page)).toHaveCount(100);
  const other = await context.newPage();
  await other.goto("/ui/work?repo=harbour"); // its API calls have no mock: the repo it keeps comes from its address
  await expect(page.locator("html")).toHaveAttribute("data-heard", "1");
  await page.waitForTimeout(500); // time for an answer, had there been one
  expect(await page.locator("html").getAttribute("data-heard")).toBe("1");
  expect(await other.locator("html").getAttribute("data-heard")).toBeNull();
  expect(await other.evaluate(() => localStorage.getItem("work-repo"))).toBe("harbour"); // the one opened last
  await expect(page).toHaveURL(/repo=forge$/);
});

test("the repo picked is kept for the other Work pages, and the list itself opens on every repo", async ({ page }) => {
  await page.goto("/ui/work");
  await page.getByLabel(/^Repo/).selectOption("forge");
  await expect(rows(page)).toHaveCount(100);
  await page.getByRole("navigation", { name: "Work" }).getByRole("link", { name: "History" }).click();
  await expect(page).toHaveURL(/\/ui\/work\/history\?repo=forge$/);
  await page.goto("/ui/work");
  await expect(rows(page)).toHaveCount(EVERY.rows.length);
  await expect(page).not.toHaveURL(/repo=/);
});

test("ticks across repos go in one hand-off, which the server splits per repo", async ({ page, api }) => {
  api.answer("/audit/work/handoff", { json: fixture("packs/handoff.json") });
  await page.goto("/ui/work");
  await page.getByLabel("Select every open pack on this page").check();
  await expect(page.getByText("the 25 most severe of each repo are handed over")).toBeVisible();
  await page.getByRole("button", { name: /^Hand over \d+ selected$/ }).click();
  const asked = new URL(api.calls.find((c) => c.includes("/work/handoff"))?.split(" ")[1] ?? "", "http://x").searchParams;
  expect(asked.get("repo")).toBeNull(); // no repo: one part per repo
  expect(new Set(asked.get("ids")?.split(",").map((id) => id.split("-")[1]))).toEqual(new Set(["forge", "harbour"]));
});

test("a link to the packs list it replaced keeps its statuses, class and order", async ({ page, api }) => {
  await page.goto("/ui/work?cols=open,claimed&cls=resource_leak&sort=moved");
  await expect(rows(page).first()).toBeVisible();
  const asked = decodeURIComponent(api.calls[0] ?? "");
  expect(asked).toContain("show=todo,in_flight&");
  expect(asked).toContain("cls=resource_leak");
  expect(asked).toContain("sort=updated");
  const show = page.getByRole("group", { name: "Statuses to show" });
  await expect(show.getByRole("button", { pressed: true })).toHaveText([/To do/, /In flight/]);
  await expect(page.getByLabel("Order")).toHaveValue("updated");
});

test("open an item, step to the next, and return to the same filters and place", async ({ page }) => {
  const high = fixture<Queue>("work/queue-forge-high.json").rows;
  await page.goto("/ui/work?repo=forge&severity=HIGH");
  await expect(rows(page)).toHaveCount(high.length);
  await rows(page).first().locator("[data-row]").click();
  const panel = panelOf(page);
  await expect(panel).toContainText(`1 of ${high.length}`);
  await page.keyboard.press("j");
  await expect(panel).toContainText(`2 of ${high.length}`);
  await page.keyboard.press("Escape");
  await expect(panel).toBeHidden();
  await expect(rows(page).nth(1).locator("[data-row]")).toBeFocused();
  await rows(page).first().locator("[data-row]").click();
  await panel.getByRole("link", { name: "Full page" }).click();
  await expect(page).toHaveURL(new RegExp(`/ui/packs/${high[0]?.id}$`));
  await expect(page.getByText(`1 of ${high.length}`)).toBeVisible();
  await page.keyboard.press("j");
  await expect(page).toHaveURL(new RegExp(`/ui/packs/${high[1]?.id}$`));
  await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Work" }).click();
  await expect(page).toHaveURL(/\/ui\/work\?repo=forge&severity=HIGH$/);
  await expect(rows(page)).toHaveCount(high.length);
});

test("a row's status is saved from the list; resolving goes to the form that asks why", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/status", saved("pack-forge-0000", "wontfix"));
  await page.goto("/ui/work?repo=forge");
  const move = page.getByLabel("Move pack-forge-0000", { exact: true });
  await move.selectOption("wontfix");
  await expect(page.getByText("Moved pack-forge-0000 to wontfix")).toBeVisible();
  expect(api.sent).toEqual([{ status: "wontfix", note: "set from the work list", force: false, take_reserved: false, take_past_cap: false, fixes_dev: false, override_reason: "" }]);
  await move.selectOption("resolved");
  await expect(panelOf(page)).toBeVisible();
  await expect(page.getByText("give a reason in the pack's status form")).toBeVisible();
  expect(api.sent).toHaveLength(1);
});

test("a refused move says why and leaves the row as it was", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/status", { status: 409, json: { detail: { error: "pack-forge-0000 is already claimed", status: "claimed" } } });
  await page.goto("/ui/work?repo=forge");
  const move = page.getByLabel("Move pack-forge-0000", { exact: true });
  await move.selectOption("claimed");
  await expect(page.getByText("Not moved: 409 pack-forge-0000 is already claimed")).toBeVisible();
  await expect(move).toHaveValue("open");
});

test("a pack saved in the panel stays in the list until the panel closes", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/status", saved("pack-forge-0000", "wontfix"));
  await page.goto("/ui/work?repo=forge&open=pack-forge-0000");
  const panel = panelOf(page);
  await panel.getByLabel("Status", { exact: true }).selectOption("wontfix");
  await panel.getByRole("button", { name: "Save status" }).click();
  await expect(page.getByLabel("Move pack-forge-0000", { exact: true })).toHaveValue("wontfix");
  const lists = () => api.calls.filter((c) => c.includes("queue.json")).length;
  expect(lists()).toBe(1);
  await panel.getByRole("button", { name: "Next (J)" }).click();
  await expect(panel).toContainText("2 of 100");
  await page.keyboard.press("Escape");
  await expect.poll(lists).toBe(2);
});

test("a pack moved in the list is read again in the open panel", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/status", saved("pack-forge-0000", "claimed"));
  await page.goto("/ui/work?repo=forge&open=pack-forge-0000");
  const status = panelOf(page).getByLabel("Status", { exact: true });
  await expect(status).toHaveValue("open");
  api.answer("/audit/packs/pack-forge-0000/detail.json", { json: { ...fixture<object>("packs/detail-0.json"), status: "claimed" } });
  await page.getByLabel("Move pack-forge-0000", { exact: true }).selectOption("claimed");
  await expect(status).toHaveValue("claimed"); // else a note saved there would put the old status back
});

test("open work shows by default, and a status switched on is asked for and kept", async ({ page, api }) => {
  await page.goto("/ui/work?repo=forge");
  await expect(rows(page)).toHaveCount(100);
  const show = page.getByRole("group", { name: "Statuses to show" });
  await expect(show.getByRole("button", { pressed: true })).toHaveText([/To do/, /In flight/, /Unverified/]);
  await show.getByRole("button", { name: /Wontfix/ }).click();
  await expect.poll(() => decodeURIComponent(api.calls.at(-1) ?? "")).toContain("show=todo,in_flight,unverified,wontfix");
  await page.goto("/ui/work?repo=forge");
  await expect(show.getByRole("button", { name: /Wontfix/ })).toHaveAttribute("aria-pressed", "true");
});

test("filters go to the server, and the ticks stay while they change", async ({ page, api }) => {
  await page.goto("/ui/work?repo=forge");
  await page.getByLabel(`Select ${FORGE.rows[0]?.id}`).check();
  await page.getByRole("combobox", { name: /^Severity/ }).selectOption("HIGH");
  await expect(rows(page)).toHaveCount(fixture<Queue>("work/queue-forge-high.json").rows.length);
  await expect(page.getByText("1 pack selected")).toBeVisible();
  await page.getByLabel("Search packs").fill("cache");
  await expect.poll(() => api.calls.at(-1)).toContain("q=cache");
  await expect(page).toHaveURL(/q=cache/);
});

test("the search box follows the address: the menu's link clears it for good, and typing is kept", async ({ page, api }) => {
  await page.goto("/ui/work?repo=forge");
  const box = page.getByLabel("Search packs");
  await box.pressSequentially("cache", { delay: 60 });
  await expect(page).toHaveURL(/q=cache/);
  await expect(box).toHaveValue("cache");
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Work", exact: true }).click();
  await expect(page).not.toHaveURL(/q=/);
  await expect(box).toHaveValue("");
  await page.waitForTimeout(400); // longer than the pause after typing: nothing puts the old search back
  await expect(page).not.toHaveURL(/q=/);
  expect(api.calls.at(-1)).not.toContain("q=");
  await page.goBack();
  await expect(box).toHaveValue("cache");
  await page.waitForTimeout(400);
  await expect(page).toHaveURL(/q=cache/);
});

test("a second page is asked for, and changing a filter goes back to the first", async ({ page }) => {
  await page.goto("/ui/work?repo=forge");
  await page.getByRole("button", { name: "Next page" }).click();
  await expect(page).toHaveURL(/offset=100/);
  await expect(rows(page)).toHaveCount(FORGE.total - 100);
  await page.getByRole("combobox", { name: /^Severity/ }).selectOption("HIGH");
  await expect(page).not.toHaveURL(/offset/);
});

test("one click hands over the next set: the most severe open packs nobody holds, copied", async ({ page, api, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.goto("/ui/work?repo=forge");
  await expect(page.getByRole("button", { name: /^Select the|^Select all/ })).toHaveCount(0); // no separate select step
  const go = page.getByRole("button", { name: "Hand over the next 25" });
  await expect(page.getByText(`${FORGE.open} ready. The button copies the 25 most severe`)).toBeVisible();
  await expect(page.getByRole("button", { name: "Clear" })).toHaveCount(0);
  await go.click();
  const line = fixture<{ instruction: string }>("work/handoff.json").instruction;
  await expect(page.getByLabel("Agent instruction")).toHaveValue(line);
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(line);
  await expect(page.getByRole("region", { name: "Agent hand-off" })).toContainText("Copied.");
  await expect(page.getByRole("button", { name: "Copy again" })).toBeVisible();
  const asked = new URL(api.calls.find((c) => c.includes("/work/handoff"))?.split(" ")[1] ?? "", "http://x").searchParams;
  expect(asked.get("repo")).toBe("forge");
  expect(asked.get("ids")?.split(",")).toEqual(FORGE.next_up);
});

test("only open and unverified packs can be ticked, and ticks are what goes, capped at the most severe", async ({ page, api }) => {
  await page.goto("/ui/work?repo=forge");
  const claimed = FORGE.rows.find((r) => r.status === "claimed")?.id ?? "";
  await expect(page.getByLabel(`Select ${claimed}`)).toBeDisabled();
  await page.getByLabel("Select every open pack on this page").check();
  await expect(page.getByText("the 25 most severe are handed over")).toBeVisible();
  await page.getByRole("button", { name: "Hand over 25 selected" }).click();
  const asked = new URL(api.calls.find((c) => c.includes("/work/handoff"))?.split(" ")[1] ?? "", "http://x").searchParams;
  expect(asked.get("ids")?.split(",")).not.toContain(claimed);
  await page.getByRole("button", { name: "Clear" }).click();
  await expect(page.getByRole("button", { name: "Hand over the next 25" })).toBeVisible();
});

test("a ticked pack that has since been claimed is no longer selected", async ({ page, api }) => {
  await page.goto("/ui/work?repo=forge");
  const id = FORGE.rows[0]?.id;
  await page.getByLabel(`Select ${id}`).check();
  api.answer("/audit/work/queue.json", { json: { ...FORGE, rows: FORGE.rows.map((r) => (r.id === id ? { ...r, status: "claimed", group: "in_flight" } : r)) } });
  await page.getByRole("combobox", { name: /^Severity/ }).selectOption("MEDIUM");
  await expect(page.getByLabel(`Select ${id}`)).toBeDisabled();
  await expect(page.getByLabel(`Select ${id}`)).not.toBeChecked();
  await expect(page.getByRole("button", { name: /^Hand over the next/ })).toBeVisible(); // nothing is ticked
});

test("a row opens the pack beside the list, with its brief, its full page and its own hand-off", async ({ page, api }) => {
  api.answer("/audit/work/handoff", { json: fixture("packs/handoff.json") });
  await page.goto("/ui/work?repo=forge");
  await rows(page).first().getByRole("link").first().click();
  const panel = panelOf(page);
  await expect(panel.getByRole("heading", { name: "Recommendation" })).toBeVisible();
  await expect(panel.getByRole("link", { name: "Full page" })).toHaveAttribute("href", "/ui/packs/pack-forge-0000");
  await panel.getByRole("button", { name: "Copy agent instruction" }).click();
  await expect(panel.getByLabel("Agent instruction")).toBeVisible();
  expect(api.calls.some((c) => c.includes("ids=pack-forge-0000"))).toBe(true);
});

test("a draft PR is a link only when its address is https", async ({ page, api }) => {
  const [a, b] = FORGE.rows;
  api.answer("/audit/work/queue.json", { json: { ...FORGE, rows: [{ ...a, draft_pr_url: "javascript:alert(1)" }, { ...b, draft_pr_url: "https://git.example/forge/pull/7" }] } });
  await page.goto("/ui/work?repo=forge");
  await expect(rows(page)).toHaveCount(2);
  await expect(rows(page).nth(1).getByRole("link", { name: "PR" })).toHaveAttribute("href", "https://git.example/forge/pull/7");
  await expect(rows(page).nth(0).getByRole("link", { name: "PR" })).toHaveCount(0);
  await page.goto("/ui/work/pack-loop"); // its second outcome carries a javascript: address
  await expect(rows(page)).toHaveCount(3);
  await expect(page.getByRole("link", { name: "PR", exact: true })).toHaveCount(1);
  expect(await page.locator("a[href^='javascript']").count()).toBe(0);
});

test("a slow answer for a repo the user has left is dropped, and its ticks with it", async ({ page }) => {
  let release = () => {};
  const held = new Promise<void>((r) => { release = r; });
  let answered = false;
  await page.route(/queue\.json\?repo=harbour/, async (route) => { await held; await route.fallback().catch(() => {}); answered = true; });
  await page.goto("/ui/work?repo=forge");
  await page.getByLabel(`Select ${FORGE.rows[0]?.id}`).check();
  await page.getByLabel(/^Repo/).selectOption("harbour");
  await expect(rows(page)).toHaveCount(0); // never forge's rows under harbour's name
  await page.getByLabel(/^Repo/).selectOption("forge");
  await expect(rows(page)).toHaveCount(100);
  await expect(page.getByRole("button", { name: /^Hand over the next/ })).toBeVisible(); // nothing is ticked
  release();
  await expect.poll(() => answered).toBe(true);
  await expect(page.getByLabel(`Select ${FORGE.rows[0]?.id}`)).toBeVisible();
  await expect(rows(page)).toHaveCount(100);
});

test("an error answer is shown as an error, with none of the last repo's packs", async ({ page, api }) => {
  await page.goto("/ui/work?repo=forge");
  await expect(rows(page)).toHaveCount(100);
  api.answer("/audit/work/queue.json", { status: 500, json: { detail: "index unreadable", rows: [], repos: [] } });
  await page.getByLabel(/^Repo/).selectOption("harbour");
  await expect(page.getByRole("alert").filter({ hasText: "index unreadable" })).toBeVisible();
  await expect(rows(page)).toHaveCount(0);
});

test("a failed hand-off says why", async ({ page, api }) => {
  api.answer("/audit/work/handoff", { status: 503, json: { detail: "try again" } });
  await page.goto("/ui/work?repo=forge");
  await page.getByLabel(`Select ${FORGE.rows[0]?.id}`).check();
  await page.getByRole("button", { name: "Hand over 1 selected" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "try again" })).toBeVisible();
});

test("the pack loop page shows the last run, and the clear-packs lines come from the route", async ({ page }) => {
  await page.goto("/ui/work/pack-loop?repo=forge");
  await expect(page.getByRole("group", { name: "Last run" })).toContainText("no packs left to try");
  await expect(rows(page).nth(2)).toContainText("ran the whole test suite twice");
  const lines = (name: string) => fixture<{ slash: string; instruction: string }>(`work/${name}.json`);
  await expect(page.getByLabel("Agent instruction")).toHaveValue(lines("clear-packs-forge").instruction);
  await page.getByRole("group", { name: "Clear packs" }).getByLabel("Severity").selectOption("high");
  await page.getByLabel("Packs to take, or all").fill("3");
  await expect(page.getByLabel("Slash command")).toHaveValue(lines("clear-packs-high").slash);
  await page.getByLabel("Packs to take, or all").fill("");
  await page.getByRole("group", { name: "Clear packs" }).getByLabel("Severity").selectOption("all");
  await page.getByLabel(/name the repo/).click();
  await expect(page.getByLabel("Slash command")).toHaveValue(lines("clear-packs").slash);
});

test("a bad count answers with the usage, and a failed loop report leaves the hand-off", async ({ page, api }) => {
  api.answer("/audit/pack-loop.json", { status: 500, json: { detail: "report unreadable" } });
  await page.goto("/ui/work/pack-loop?repo=forge");
  await expect(page.getByRole("alert").filter({ hasText: "report unreadable" })).toBeVisible();
  await expect(page.getByLabel("Agent instruction")).toBeVisible();
  api.answer("/audit/work/clear-packs", { status: 422, json: { detail: "count must be a whole number of packs, or all\n\nUsage: ..." } });
  await page.getByLabel("Packs to take, or all").fill("x");
  await expect(page.getByRole("alert").filter({ hasText: "count must be a whole number" })).toBeVisible();
  await expect(page.getByLabel("Agent instruction")).toHaveCount(0); // not the last count's lines
});

test("the unblock card lists the blocked agent PRs and copies the route's line", async ({ page }) => {
  const unblock = fixture<{ instruction: string; prompt: string; items: { repo: string; number: number; author: string }[] }>("work/unblock.json");
  await page.goto("/ui/work/pack-loop");
  await expect(page.getByLabel("Unblock instruction", { exact: true })).toHaveValue(unblock.instruction);
  await expect(page.getByLabel("Full unblock instructions")).toHaveValue(unblock.prompt);
  for (const i of unblock.items) {
    await expect(page.getByRole("row").filter({ hasText: `${i.repo}#${i.number}` })).toContainText(i.author);
  }
});

test("the pack loop page says when nothing has run", async ({ page, api }) => {
  api.answer("/audit/pack-loop.json", { json: { last: null, days: [] } });
  await page.goto("/ui/work/pack-loop");
  await expect(page.getByText("No run report yet.")).toBeVisible();
});

test("the pack loop page shows what its sessions ended in, and a failed read of that leaves the rest", async ({ page, api }) => {
  await page.goto("/ui/work/pack-loop");
  const errors = page.locator("main section.card").filter({ has: page.getByRole("heading", { name: "Provider errors in the pack loop", exact: true }) });
  await expect(errors.getByRole("img", { name: /sessions per provider over 30 days/ })).toBeVisible();
  await expect(errors).toContainText("6 of 87 sessions ended in an error");
  await errors.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog").getByRole("row").filter({ hasText: "xAI" })).toContainText(/21\s*2\s*1\s*18/); // sessions, errors, at a limit, the rest
  await page.keyboard.press("Escape");
  await expect(page).not.toHaveURL(/[?&]data=/); // its history step; a reload during it is aborted
  await expect(errors.getByRole("row").filter({ hasText: "429" })).toContainText("new");
  api.answer("/audit/night/provider-errors.json", { status: 500, json: { detail: "log unreadable" } });
  await page.reload();
  await expect(page.getByRole("alert").filter({ hasText: "log unreadable" })).toBeVisible();
  await expect(page.getByRole("group", { name: "Last run" })).toBeVisible();
});

test("history shows the trend as charts and tables, and the packs closed last", async ({ page, api }) => {
  await page.goto("/ui/work/history?repo=forge");
  await expect(page.getByRole("img", { name: "Packs closed per week in forge, by outcome" })).toBeVisible();
  const closed = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Closed per week", exact: true }) });
  await closed.getByRole("button", { name: "View data" }).click();
  await expect(page).toHaveURL(/data=closed/);
  await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(26);
  await page.keyboard.press("Escape");
  await expect(page.getByRole("img", { name: /Open packs per night in forge, split into to do, in flight and unverified/ })).toBeVisible();
  await expect(rows(page)).toHaveCount(50);
  await page.getByRole("combobox", { name: "Outcome" }).selectOption("wontfix");
  await expect.poll(() => api.calls.at(-1)).toContain("show=wontfix&");
});

test("history says why a repo has no chart yet, and keeps the trend when the list fails", async ({ page, api }) => {
  api.answer("/audit/work/queue.json", { status: 500, json: { detail: "index unreadable" } });
  await page.goto("/ui/work/history?repo=harbour");
  await expect(page.getByText("No closures recorded yet")).toBeVisible();
  await expect(page.getByText(/Counting since 15 Dec/)).toBeVisible();
  await expect(page.getByRole("alert").filter({ hasText: "index unreadable" })).toBeVisible();
});

for (const path of ["/ui/work?repo=forge", "/ui/work/pack-loop?repo=forge", "/ui/work/triage?repo=forge", "/ui/work/history?repo=forge", "/ui/agents/tokens"]) {
  test(`${path} fits a phone with no sideways scroll`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.getByRole("table").first()).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390);
  });
}

test("the packs list's old address opens Work with the same filters", async ({ page }) => {
  await page.goto("/ui/packs?repo=forge&severity=HIGH");
  await expect(page).toHaveURL(/\/ui\/work\?repo=forge&severity=HIGH$/);
  await expect(rows(page)).toHaveCount(fixture<Queue>("work/queue-forge-high.json").rows.length);
  const menu = page.getByRole("navigation", { name: "Main" });
  await expect(menu.getByRole("link", { name: "Packs" })).toHaveAttribute("aria-current", "page");
});

test("legacy status/cols links keep their status filter when another filter changes", async ({ page, api }) => {
  await page.goto("/ui/work?status=resolved");
  await expect(rows(page).first()).toBeVisible();
  await page.getByRole("combobox", { name: /^Severity/ }).selectOption("HIGH");
  await expect(page).toHaveURL(/show=resolved/);
  await expect(page).not.toHaveURL(/status=/);
  await expect.poll(() => decodeURIComponent(api.calls.at(-1) ?? "")).toContain("show=resolved");
});

test("moving a ticked pack to a hidden closed status drops its selection", async ({ page, api }) => {
  const id = FORGE.rows[0]?.id ?? "";
  await page.goto("/ui/work?repo=forge");
  await page.getByLabel(`Select ${id}`).check();
  await expect(page.getByRole("button", { name: "Hand over 1 selected" })).toBeEnabled();
  api.answer(`/audit/packs/${id}/status`, saved(id, "wontfix"));
  api.answer("/audit/work/queue.json", { json: { ...FORGE, rows: FORGE.rows.filter((r) => r.id !== id) } });
  await page.getByLabel(`Move ${id}`, { exact: true }).selectOption("wontfix");
  await expect(page.getByText(`Moved ${id} to wontfix`)).toBeVisible();
  await expect(page.getByRole("button", { name: /^Hand over the next/ })).toBeVisible(); // nothing is ticked
});

test("world-model reference packs cannot be ticked for hand-off", async ({ page, api }) => {
  const world = { ...FORGE.rows[0], id: "pack-world-forge", kind: "world_model", kind_label: "World model", status: "open", group: "todo" };
  api.answer("/audit/work/queue.json", { json: { ...FORGE, rows: [world], total: 1, open: 0, next_up: [] } });
  await page.goto("/ui/work?repo=forge&layer=world_model");
  await expect(page.getByLabel("Select pack-world-forge")).toBeDisabled();
  await expect(page.getByLabel("Select every open pack on this page")).toBeDisabled();
});

test("ticks made under every repo are never handed over under one repo's name", async ({ page }) => {
  await page.goto("/ui/work");
  const two = EVERY.rows.filter((r) => r.status === "open").slice(0, 2).map((r) => r.id);
  for (const id of two) await page.getByLabel(`Select ${id}`).check();
  await expect(page.getByText("2 packs selected")).toBeVisible();
  await page.evaluate(() => window.history.pushState(null, "", "/ui/work?repo=forge")); // as a link or Forward would
  await expect(rows(page)).toHaveCount(100);
  await expect(page.getByRole("button", { name: /^Hand over the next/ })).toBeVisible(); // none of them is ticked here
  await page.goBack();
  await expect(page.getByText("2 packs selected")).toBeVisible(); // back under every repo, they are there again
});

test("across repos the cap is per repo: the count is what goes, and the warning only when a repo is over", async ({ page }) => {
  await page.goto("/ui/work");
  const harbour = EVERY.rows.filter((r) => r.repo === "harbour" && r.status === "open").map((r) => r.id);
  for (const id of harbour) await page.getByLabel(`Select ${id}`).check();
  const forge = EVERY.rows.filter((r) => r.repo === "forge" && r.status === "open").map((r) => r.id).slice(0, 25);
  for (const id of forge) await page.getByLabel(`Select ${id}`).check();
  const n = harbour.length + forge.length;
  await expect(page.getByText(`${n} packs selected`)).toBeVisible(); // over 25 in all, but no repo over 25
  await expect(page.getByRole("button", { name: `Hand over ${n} selected` })).toBeVisible();
  await page.getByLabel("Select every open pack on this page").check();
  await expect(page.getByText("the 25 most severe of each repo are handed over")).toBeVisible();
  const harbourAll = EVERY.rows.filter((r) => r.repo === "harbour" && ["open", "unverified"].includes(r.status)).length;
  await expect(page.getByRole("button", { name: `Hand over ${25 + harbourAll} selected` })).toBeVisible();
});

test("a status moved from a row is said beside the selection, not in its place", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/status", saved("pack-forge-0000", "claimed"));
  await page.goto("/ui/work?repo=forge");
  await page.getByLabel(`Select ${FORGE.rows[1]?.id}`).check();
  await page.getByLabel("Move pack-forge-0000", { exact: true }).selectOption("claimed");
  await expect(page.getByText("Moved pack-forge-0000 to claimed")).toBeVisible();
  await expect(page.getByText("1 pack selected")).toBeVisible();
});

test("a filter changed after a save in the panel reads only the new list", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/status", saved("pack-forge-0000", "wontfix"));
  await page.goto("/ui/work?repo=forge&open=pack-forge-0000");
  await panelOf(page).getByLabel("Status", { exact: true }).selectOption("wontfix");
  await panelOf(page).getByRole("button", { name: "Save status" }).click();
  await expect(page.getByLabel("Move pack-forge-0000", { exact: true })).toHaveValue("wontfix");
  const before = api.calls.filter((c) => c.includes("queue.json")).length;
  await page.getByRole("combobox", { name: /^Severity/ }).selectOption("HIGH");
  await expect(rows(page)).toHaveCount(fixture<Queue>("work/queue-forge-high.json").rows.length);
  await page.waitForTimeout(200);
  const after = api.calls.filter((c) => c.includes("queue.json")).slice(before);
  expect(after).toHaveLength(1);
  expect(after[0]).toContain("severity=HIGH");
});

test("a pack whose file is gone still opens beside the list, from its row", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/detail.json", { status: 404, json: { detail: "Pack 'pack-forge-0000' not found." } });
  await page.goto("/ui/work?repo=forge&open=pack-forge-0000");
  const panel = panelOf(page);
  await expect(panel.getByRole("heading", { name: FORGE.rows[0]?.title ?? "" })).toBeVisible();
  await expect(panel.getByRole("heading", { name: "What proves it" })).toBeVisible();
  await expect(panel.getByRole("alert")).toHaveCount(0);
});

test("a repo reached by a link is the one the other Work pages open on", async ({ page }) => {
  await page.goto("/ui/work?repo=harbour");
  await expect(rows(page)).toHaveCount(fixture<Queue>("work/queue-harbour.json").rows.length);
  await page.goto("/ui/work?repo=forge");
  await expect(rows(page)).toHaveCount(100);
  await page.getByRole("navigation", { name: "Work" }).getByRole("link", { name: "History" }).click();
  await expect(page).toHaveURL(/\/ui\/work\/history\?repo=forge$/);
});

test("the next set off the page is counted under the repo the server names, not one read from the id", async ({ page, api }) => {
  const off = Array.from({ length: 30 }, (_, i) => `pack-f00d${i}`); // `pack-<finding id>`: no repo in it
  const repos = Object.fromEntries(off.map((id, i) => [id, i < 28 ? "forge" : "harbour"]));
  api.answer("/audit/work/queue.json", { json: { ...EVERY, next_up: off, next_up_repos: repos, open: 30 } });
  await page.goto("/ui/work");
  await expect(page.getByRole("button", { name: "Hand over the next 27" })).toBeVisible(); // forge's 28 capped at 25, harbour's 2
});

test("a status saved in the panel stays when a filter leaves the list as it was", async ({ page, api }) => {
  api.answer("/audit/packs/pack-forge-0000/status", saved("pack-forge-0000", "wontfix"));
  await page.goto("/ui/work?repo=forge&open=pack-forge-0000");
  await panelOf(page).getByLabel("Status", { exact: true }).selectOption("wontfix");
  await panelOf(page).getByRole("button", { name: "Save status" }).click();
  await expect(page.getByLabel("Move pack-forge-0000", { exact: true })).toHaveValue("wontfix");
  await page.getByLabel(/^Repo/).selectOption("forge"); // the same repo: nothing is read again
  await expect(panelOf(page)).toBeHidden();
  await expect(page.getByLabel("Move pack-forge-0000", { exact: true })).toHaveValue("wontfix");
  await expect(page.getByLabel("Select pack-forge-0000")).toBeDisabled();
});

test("a failed hand-off for one repo isn't shown under another", async ({ page, api }) => {
  api.answer("/audit/work/handoff", { status: 503, json: { detail: "try again" } });
  await page.goto("/ui/work?repo=forge");
  await page.getByLabel(`Select ${FORGE.rows[0]?.id}`).check();
  await page.getByRole("button", { name: "Hand over 1 selected" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "try again" })).toBeVisible();
  await page.evaluate(() => window.history.pushState(null, "", "/ui/work?repo=harbour")); // as a link or Forward would
  await expect(rows(page)).toHaveCount(fixture<Queue>("work/queue-harbour.json").rows.length);
  await expect(page.getByRole("alert").filter({ hasText: "try again" })).toBeHidden();
});

test("triage lists a repo's tasks by kind, and a task is picked up with its own packs", async ({ page, api }) => {
  await page.goto("/ui/work/triage");
  await expect(rows(page)).toHaveCount(5);
  await page.getByLabel(/^Repo/).selectOption("forge");
  await expect(rows(page)).toHaveCount(4);
  await expect(page).toHaveURL(/repo=forge/);
  await expect(rows(page).last()).toContainText("Agents refused it: what to do is your choice");
  await expect(rows(page).last()).toContainText("take it in the next major version, or leave the fields");
  await page.getByRole("button", { name: "Hand over forge/cli.py" }).click();
  await expect(page.getByLabel("Agent instruction")).toBeVisible();
  const asked = new URL(api.calls.find((c) => c.includes("/work/handoff"))?.split(" ")[1] ?? "", "http://x").searchParams;
  expect(asked.get("repo")).toBe("forge");
  expect(asked.get("ids")?.split(",")).toHaveLength(25);
  await page.getByRole("button", { name: /^Needs a person/ }).click();
  await expect(rows(page)).toHaveCount(1);
  await expect(rows(page)).toContainText("needs a person and a harness-change");
  await expect(page.getByLabel("Agent instruction")).toHaveCount(0); // the last task's line never stays over another list
});

test("triage says when a task was reported and expires, and orders the whole list by either", async ({ page, api }) => {
  await page.clock.setFixedTime(new Date("2026-12-16T09:00:00Z"));
  await page.goto("/ui/work/triage?repo=forge");
  await expect(rows(page).first()).toContainText("2 d ago");
  await expect(rows(page).first()).toContainText("in 27 d");
  await page.getByLabel(/^Order/).selectOption("expires");
  await expect(page).toHaveURL(/sort=expires/);
  await expect(rows(page).first()).toContainText("forge/cli.py");
  await expect(rows(page).first()).toContainText("in 3 d");
  expect(api.calls.some((c) => c.includes("/work/triage") && c.includes("sort=expires"))).toBe(true);
});

test("the queue draws the backlog by status and by repo, and explains its words", async ({ page }) => {
  await page.goto("/ui/work");
  const c = (EVERY as unknown as { counts: Record<string, number> }).counts;
  await expect(page.getByRole("img", { name: new RegExp(`^Packs by status: To do ${c.todo}, In flight ${c.in_flight}, Unverified ${c.unverified}, Resolved ${c.resolved}`) })).toBeVisible();
  await expect(page.getByRole("img", { name: /^Open packs per repo, split into to do, in flight and unverified; the most are in forge/ })).toBeVisible();
  await page.getByRole("button", { name: "View data" }).click();
  const repos = (EVERY as unknown as { repos: { repo: string }[] }).repos;
  await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(repos.length);
  await expect(page.getByRole("dialog").getByRole("link", { name: "harbour" })).toHaveAttribute("href", "/ui/work?repo=harbour");
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "About the statuses" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "claimed or in progress" })).toBeVisible();
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "About score" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "A pack's priority number" })).toBeVisible();
  await page.goto("/ui/work?repo=forge"); // one repo: its packs alone, so no chart across repos
  await expect(rows(page)).toHaveCount(100);
  await expect(page.getByRole("img", { name: /^Open packs per repo/ })).toHaveCount(0);
});

test("triage draws the tasks by repo and kind, and splits a task's packs by severity", async ({ page }) => {
  await page.goto("/ui/work/triage");
  await expect(page.getByRole("img", { name: /^Triage tasks per repo, by kind; the most are in forge, 4/ })).toBeVisible();
  await page.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog").getByRole("row").filter({ hasText: "harbour" })).toContainText(/1\s*0\s*0\s*0\s*1/);
  await page.keyboard.press("Escape");
  await expect(rows(page).filter({ hasText: "forge/cli.py" }).getByRole("img", { name: /Medium 20, Low 10/ })).toBeVisible();
  await page.getByRole("button", { name: "About the kinds of task" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "only a person may make" })).toBeVisible();
});

test("the pack loop draws its nights, and keeps what a run skipped and its CI fixes behind links", async ({ page }) => {
  const loop = fixture<{ days: { date: string }[]; last: { preflight: { id: string }[]; ci: unknown[] } }>("work/pack-loop.json");
  await page.clock.setFixedTime(new Date("2026-12-16T09:00:00Z")); // the fixture's year: a date of another year shows it
  await page.goto("/ui/work/pack-loop");
  await expect(page.getByRole("img", { name: /^Pack-loop sessions per night, split into those that resolved/ })).toBeVisible();
  await expect(page.getByRole("img", { name: /^Pack-loop spend per night, stacked by model/ })).toBeVisible();
  await expect(page.getByText("1 night with no bar never ran.")).toBeVisible(); // the fixture has no 11 December
  await expect(page.getByRole("img", { name: "Open 1, Claimed 1, Resolved 1" })).toBeVisible();
  const nights = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Sessions per night", exact: true }) });
  await nights.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(loop.days.length);
  await expect(page.getByRole("dialog").getByRole("row").filter({ hasText: "Tue 15 Dec" })).toContainText("opus-5-5 4/6 · grok-4.7 2/3"); // each model's resolves
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "View skipped packs" }).click();
  await expect(page.getByRole("dialog").getByRole("row").filter({ hasText: loop.last.preflight[0]?.id ?? "" })).toContainText("code_gone");
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "View CI fix sessions" }).click();
  await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(loop.last.ci.length);
  await page.keyboard.press("Escape");
  await page.getByRole("button", { name: "About lease" }).click();
  await expect(page.getByRole("tooltip").filter({ hasText: "A short hold on an agent's pull request" })).toBeVisible();
  // monitoring first, then the two hand-offs under their own heading
  const order = await page.locator("main h2").allTextContents();
  expect(order.indexOf("Provider errors in the pack loop")).toBeLessThan(order.indexOf("Hand work to your own agent"));
  expect(order.indexOf("Hand work to your own agent")).toBeLessThan(order.indexOf("Clear packs from your own agent"));
});

test("history with no repo picked draws every repo's open work, and its table leads to a repo", async ({ page }) => {
  await page.goto("/ui/work/history");
  await expect(page.getByRole("img", { name: /^Open packs per repo/ })).toBeVisible();
  await page.getByRole("button", { name: "View data" }).click();
  await page.getByRole("dialog").getByRole("link", { name: "harbour" }).click();
  await expect(page).toHaveURL(/\/ui\/work\/history\?repo=harbour$/);
  await expect(page.getByText(/Counting since 15 Dec/)).toBeVisible();
});

test("a pack's history window opened by the address shows in the panel, whose history starts folded", async ({ page }) => {
  await page.goto("/ui/work?repo=forge&open=pack-forge-0001&data=history");
  const window = page.getByRole("dialog", { name: "Status history" });
  await expect(window).toBeVisible(); // a window in a closed fold would hold the page and show nothing
  await expect(window.locator("tbody tr")).toHaveCount(2);
  await page.keyboard.press("Escape");
  await expect(window).toBeHidden();
  await expect(panelOf(page).getByRole("list", { name: "Status history" })).toBeVisible();
});

test("triage keeps its chart by repo while a filter's answer is on its way", async ({ page }) => {
  await page.goto("/ui/work/triage");
  const chart = page.getByRole("img", { name: /^Triage tasks per repo/ });
  await expect(chart).toBeVisible();
  let release = () => {};
  const held = new Promise<void>((done) => { release = done; });
  await page.route(/\/audit\/work\/triage\?.*kind=urgent/, async (route) => { await held; await route.fallback(); });
  await page.getByRole("button", { name: /^Urgent/ }).click();
  await expect(page.getByText("Loading…")).toBeVisible();
  await expect(chart).toBeVisible(); // the switches under it stay where they were clicked
  release();
  await expect(rows(page).first()).toBeVisible();
});

test("triage draws only the repos with the most tasks, and keeps every repo in the table", async ({ page, api }) => {
  const triage = fixture<{ repos: { repo: string; urgent: number; file: number; person: number; decide: number }[] }>("work/triage.json");
  const repos = Array.from({ length: 30 }, (_, i) => ({ repo: `repo-${String(i).padStart(2, "0")}`, urgent: 30 - i, file: 0, person: 0, decide: 0 }));
  api.answer("/audit/work/triage", { json: { ...triage, repos } });
  await page.goto("/ui/work/triage");
  const chart = page.getByRole("img", { name: /^Triage tasks per repo, by kind; the most are in repo-00, 30/ });
  await expect(chart).toBeVisible();
  expect((await chart.boundingBox())!.height).toBeLessThan(400); // thirty bars would be a thousand pixels over the tasks
  await expect(page.getByText("The 6 repos with the most tasks; the rest are added up.")).toBeVisible();
  await page.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(30);
});

test("a blocked pack says why, can't be ticked, and links what unblocks it", async ({ page, api }) => {
  const [a, b] = FORGE.rows;
  const blocked = {
    agent: "claude-code:claude-opus-5.6", at: "2026-01-09T03:00:00+00:00", message: "The check lives in harbour's API. Our half merged in example/forge#5.",
    unblocked_by: { url: "https://github.com/example/harbour/pull/9", label: "example/harbour#9", kind: "PR" },
    mentioned: [{ url: "https://github.com/example/forge/issues/5", label: "example/forge#5", kind: "" }],
  };
  api.answer("/audit/work/queue.json", { json: { ...FORGE, rows: [{ ...a, blocked }, b], total: 2, open: 2, blocked: 1, next_up: [b?.id] } });
  api.answer(`/audit/packs/${a?.id}/detail.json`, { json: { ...fixture<object>("packs/detail-0.json"), blocked } });
  await page.goto("/ui/work?repo=forge");
  await expect(page.getByText("1 ready, 1 blocked on another repo")).toBeVisible();
  await expect(page.getByLabel(`Select ${a?.id}`)).toBeDisabled();
  await page.getByLabel("Select every open pack on this page").check();
  await expect(page.getByRole("button", { name: "Hand over 1 selected" })).toBeVisible();
  await page.getByRole("button", { name: `Why ${a?.id} is blocked` }).hover();
  await expect(page.getByRole("tooltip").filter({ hasText: "The check lives in harbour's API" })).toBeVisible();
  await rows(page).first().getByRole("link").first().click();
  const note = panelOf(page).getByRole("note", { name: "Blocked on another repo" });
  await expect(note.getByRole("link", { name: "PR example/harbour#9" })).toHaveAttribute("href", blocked.unblocked_by.url);
  await expect(note).toContainText("Mentioned in the report: example/forge#5");
  await expect(panelOf(page).getByRole("button", { name: "Copy agent instruction" })).toHaveCount(0);
});

test("a repo with too many open PRs says which to clear first, unless the packs were picked by hand", async ({ page, api }) => {
  await page.goto("/ui/work?repo=forge");
  await expect(rows(page).first()).toBeVisible();
  const first = page.getByRole("region", { name: "Open pull requests to clear first" });
  await expect(first).toHaveCount(0);
  await page.goto("/ui/work?repo=harbour");
  await expect(first).toContainText("Agents can finish 16 here, and the limit is 15");
  await expect(first.getByLabel("Clear-first instruction")).toHaveValue(/audit\/work\/clear-first\?repo=harbour&format=text/);
  await first.getByText("The pull requests, oldest first").click();
  await expect(first.locator("tbody tr")).toHaveCount(3);
  await expect(first).toContainText("And 13 more.");
  api.answer("/audit/work/handoff", { json: fixture("packs/handoff.json") });
  const asked = () => api.calls.filter((c) => c.includes("/work/handoff")).map((c) => new URL(c.split(" ")[1] ?? "", "http://x").searchParams.get("named"));
  const give = page.getByRole("button", { name: /^Hand over the next/ });
  await give.click();
  await expect.poll(asked).toEqual([null]);
  await first.getByLabel(/Hand over packs anyway/).check();
  await give.click();
  await expect.poll(asked).toEqual([null, "true"]);
});

test("the tick that hands packs over anyway stays with its repo on Back", async ({ page, api }) => {
  // both repos over the limit, so the box shows in each
  api.answer("/audit/work/clear-first", { json: fixture("work/clear-first-harbour.json") });
  const box = page.getByLabel(/Hand over packs anyway/);
  await page.goto("/ui/work?repo=forge");
  await expect(box).not.toBeChecked();
  await page.evaluate(() => window.history.pushState(null, "", "/ui/work?repo=harbour")); // as a link would
  await expect(page.getByLabel("Clear-first instruction")).toBeVisible();
  await box.check();
  await page.goBack();
  await expect(page).toHaveURL(/repo=forge/);
  await expect(box).not.toBeChecked();
});

test("the last run says which repos' packs waited for open PRs", async ({ page }) => {
  await page.goto("/ui/work/pack-loop");
  await expect(page.getByText("4 packs in harbour waited for open pull requests")).toBeVisible();
  await expect(page.getByText("The open pull requests in forge weren't counted")).toBeVisible();
});
