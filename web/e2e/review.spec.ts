import { expect, fixture, rows, test } from "./mock";

const noSideScroll = (page: import("@playwright/test").Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - innerWidth);

test.describe("Overview", () => {
  test("leads with what needs attention, and each line goes to its page", async ({ page }) => {
    await page.goto("/");
    const links = page.locator(".attention a");
    await expect(links).toHaveCount(7);
    await expect(links.first()).toContainText("3 pull requests or issues are P0: other work waits on them");
    await expect(page.getByRole("link", { name: "2 pull requests are blocked" })).toHaveAttribute("href", "/ui/prs?state=blocked");
    await expect(page.getByRole("link", { name: /^4 refused packs wait for your decision/ })).toHaveAttribute("href", "/ui/decisions");
    await expect(page.getByRole("link", { name: "3 open packs are critical or high" })).toHaveAttribute("href", "/ui/work?severity=CRITICAL%2CHIGH&show=todo");
    await expect(page.getByRole("group", { name: "Headline numbers" })).toContainText("83% of $50.00 cap");
    await expect(page.getByRole("img", { name: /^Critical 1, High 2/ })).toBeVisible();
  });

  test("the findings and open packs tiles say what each one counts", async ({ page }) => {
    await page.goto("/");
    const finding = page.getByRole("button", { name: "About findings", exact: true });
    await finding.hover();
    await expect(page.getByRole("tooltip").filter({ hasText: "A finding is one problem a scan reported" })).toBeVisible();
    await expect(finding).toHaveAccessibleDescription(/a report, not work/);
    await page.mouse.move(0, 0);
    const pack = page.getByRole("button", { name: "About open packs", exact: true });
    await pack.focus();
    await expect(page.getByRole("tooltip").filter({ hasText: "A pack is one unit of agent work" })).toBeVisible();
    await page.screenshot({ path: process.env.SHOT ?? "test-results/overview-pack-info.png" });
    await page.keyboard.press("Escape");
    await expect(page.getByRole("tooltip").filter({ hasText: "A pack is one unit of agent work" })).toBeHidden();
  });

  test("a suspension is the first line, and it goes to the gates", async ({ page, api }) => {
    const text = "Autonomy suspended since 2026-12-16 (sus-d0d739270a): every agent's PRs are held. zero-tolerance gate(s) failed: evidence.seeded_recall. It lifts by itself the night evidence.seeded_recall passes, due 2026-12-19";
    const summary = fixture<{ attention: object[] }>("review/summary.json");
    api.answer("/audit/summary.json", { json: { ...summary, attention: [{ kind: "suspended", level: "critical", text }, ...summary.attention] } });
    await page.goto("/");
    const first = page.locator(".attention a").first();
    await expect(first).toContainText("every agent's PRs are held");
    await expect(first).toHaveAttribute("href", "/ui/trust/gates#gates");
  });

  test("a section that failed is named, and never reads as all clear", async ({ page, api }) => {
    api.answer("/audit/summary.json", { json: { ...fixture<object>("review/summary.json"), last_run: null, findings: null, packs: null, spend: null, prs: null, night: null, attention: [], errors: ["runs: RuntimeError: database is down"] } });
    await page.goto("/");
    await expect(page.getByRole("alert").filter({ hasText: "database is down" })).toBeVisible();
    await expect(page.getByText("some of it did not")).toBeVisible();
    await expect(page.getByText("Nothing needs you right now")).toBeHidden();
    await expect(page.getByText("ledger unavailable")).toBeVisible();
  });

  test("the tiles draw what was a sentence: pull requests by state, spend against its cap", async ({ page }) => {
    await page.goto("/");
    const tiles = page.getByRole("group", { name: "Headline numbers" });
    await expect(tiles.getByRole("img", { name: "Ready 3, Blocked 2, Waiting, pending or draft 3" })).toBeVisible();
    await expect(tiles.getByRole("link", { name: "2 blocked" })).toHaveAttribute("href", "/ui/prs?state=blocked");
    await expect(tiles.getByRole("img", { name: "83% of the $50.00 cap is spent" })).toBeVisible();
    await tiles.getByRole("button", { name: "About p0" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "other work waits on it" })).toBeVisible();
  });

  // the newest run reported 60, 6 of them wontfix: the trends page, this chart and a repo's page all leave those out
  test("findings and open packs each show how they moved, with the numbers behind View data", async ({ page }) => {
    await page.goto("/");
    const findings = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Findings by severity" }) });
    await expect(findings.getByRole("img", { name: /^Findings per run, over the last 10 runs: 106 at the first, 54 at the newest/ })).toBeVisible();
    await findings.getByRole("button", { name: "View data" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("heading", { name: "Findings per run" })).toBeVisible();
    await expect(dialog.locator("tbody tr")).toHaveCount(10);
    await expect(dialog.locator("tbody tr").first()).toContainText("repo-audit-0001");
    await expect(page).toHaveURL(/data=findings/);
    await page.keyboard.press("Escape");
    const packs = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Packs by status" }) });
    await expect(packs.getByRole("img", { name: /^Open finding packs per night, over the last 10 nights: 228 at the first, 210 at the newest/ })).toBeVisible();
    await packs.getByRole("button", { name: "View data" }).click();
    await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(10);
  });

  test("a trend that can't be read leaves its card with the newest numbers and no chart", async ({ page, api }) => {
    api.answer("/audit/findings/trends.json", { status: 500, json: { detail: "down" } });
    api.answer("/audit/trust/history.json", { status: 500, json: { detail: "down" } });
    await page.goto("/");
    await expect(page.getByRole("img", { name: /^Critical 1, High 2/ })).toBeVisible();
    await expect(page.getByRole("img", { name: /^to do 12, in flight 1, unverified 3/ })).toBeVisible();
    await expect(page.locator("main canvas")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "View data" })).toHaveCount(0);
  });

  test("the list of every page is folded away until asked for", async ({ page }) => {
    await page.goto("/");
    const fold = page.getByRole("button", { name: "All pages" });
    await expect(fold).toHaveAttribute("aria-expanded", "false");
    await fold.click();
    await expect(page.locator(".pages").getByRole("link", { name: "Repos", exact: true })).toHaveAttribute("href", "/ui/repos");
  });
});

test.describe("Repos", () => {
  test("filter and sort live in the address", async ({ page }) => {
    await page.goto("/ui/repos?sort=open_high");
    await expect(rows(page).nth(1)).toContainText("lantern");
    await page.getByLabel("Filter repos").fill("harb");
    await expect(rows(page)).toHaveCount(1);
    await expect(page).toHaveURL(/sort=open_high&q=harb$/);
  });

  test("unknown is not zero", async ({ page }) => {
    await page.goto("/ui/repos?q=quill");
    await expect(rows(page)).toContainText("not read from GitHub yet");
    await expect(rows(page)).toContainText("not polled");
  });

  test("a repo with no findings stored is not said to have none", async ({ page, api }) => {
    const d = fixture<{ repo: object }>("review/repo-forge.json");
    api.answer("/audit/repos/forge/page.json", { json: { ...d, repo: { ...d.repo, findings: null }, top_findings: [] } });
    await page.goto("/ui/repos/forge");
    await expect(page.getByText("No scan on record.")).toBeVisible();
    await expect(page.getByText("No findings.")).toHaveCount(0);
  });

  test("a repo the newest run left out shows its last numbers, their date and that run", async ({ page }) => {
    await page.goto("/ui/repos?q=harbour");
    const row = rows(page).first();
    await expect(row.getByRole("link", { name: /ago$/ })).toHaveAttribute("href", "/ui/runs/repo-audit-0000");
    await expect(row.locator('a[href="/ui/findings?run_id=repo-audit-0000&repo=harbour"]')).toBeVisible();
    await page.getByLabel("Filter repos").fill("forge");
    await expect(rows(page).first().locator('a[href="/ui/findings?repo=forge"]')).toBeVisible();
    await expect(rows(page).first().getByRole("link", { name: /ago$/ })).toHaveCount(0);
    await page.getByLabel("Filter repos").fill("quill");
    await expect(rows(page).first()).toContainText("no scan on record");
  });

  test("a row opens with the reasons behind its state", async ({ page }) => {
    await page.goto("/ui/repos");
    await page.getByRole("link", { name: "lantern", exact: true }).click();
    const panel = page.getByRole("region", { name: "Repo", exact: true });
    await expect(panel).toContainText("web: missing tools (node)");
    await expect(panel).toContainText("Dependencies pinned: fail (2 unpinned)");
    await expect(panel.getByRole("link", { name: "Full page" })).toHaveAttribute("href", "/ui/repos/lantern");
    await page.keyboard.press("j");
    await expect(panel).toContainText("holds customer data");
  });

  test("readiness is set against how fixes ended: a rate with its sample, a small sample greyed, the table behind View data", async ({ page }) => {
    await page.goto("/ui/repos");
    const card = page.locator("section.card").filter({ hasText: "Readiness against fix outcomes" });
    await expect(card.getByRole("img", { name: /^Share of resolved packs that were waived, per readiness level: 1 · Runnable — of 20 \(too few to read\); 2 · Documented 20\.0% of 20/ })).toBeVisible();
    await expect(card.getByRole("img", { name: /^Share of judged packs left unverified/ })).toContainText("13.0% of 23");
    await expect(card).toContainText("Grey: fewer than 10 judged packs");
    await expect(card.locator(".repo-rates [data-few]")).toHaveCount(4);
    await card.getByRole("button", { name: "About waived" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "the share resolved on a waiver" })).toBeVisible();
    await page.keyboard.press("Escape");
    await card.getByRole("button", { name: "View data" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.locator("tbody tr")).toHaveCount(4);
    await expect(dialog.locator("tbody tr").nth(1)).toContainText("harbour, meadow");
  });

  test("the fleet's totals lead, and each goes to its list", async ({ page }) => {
    await page.goto("/ui/repos");
    const fleet = page.getByRole("group", { name: "Fleet totals" });
    await expect(fleet).toContainText("1 in flight · 3 unverified");
    await expect(fleet).toContainText("1 repo never scanned");
    await expect(fleet).toContainText("of 7 open · 1 repo not read");
    await expect(fleet.getByRole("link", { name: "12" })).toHaveAttribute("href", "/ui/work?show=todo");
    await expect(fleet.getByRole("link", { name: "3", exact: true })).toHaveAttribute("href", "/ui/work?severity=CRITICAL%2CHIGH&show=todo");
    await fleet.getByRole("button", { name: "About high+ open packs" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "Critical or high severity" })).toBeVisible();
  });

  test("a row draws its work and findings as bars on the list's scale, a level as steps, and its headings explain", async ({ page }) => {
    await page.goto("/ui/repos?q=forge");
    const row = rows(page).first();
    await expect(row.getByRole("img", { name: "To do 6, In flight 1, Unverified 2" })).toBeVisible();
    await expect(row.getByRole("img", { name: "High+ 2, Medium and lower 8: Critical 0, High 2, Medium 5, Low 3, Info 0" })).toBeVisible();
    await expect(row.getByRole("img", { name: "Level 3 of 4: Tested" })).toBeVisible();
    await expect(row.getByRole("img", { name: "2 of 2 ready to run tests" })).toBeVisible();
    await expect(row.getByRole("link", { name: "2 high+" })).toHaveAttribute("href", "/ui/work?repo=forge&severity=CRITICAL%2CHIGH&show=todo");
    await expect(page.getByRole("group", { name: "Open packs bar" })).toContainText("In flight");
    await page.getByRole("button", { name: "About dev tip" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "Mirrors sync in the nightly rest window" })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "About readiness", exact: true }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "runs, checked, documented and guarded" })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByLabel("Filter repos").fill("");
    await page.getByRole("group", { name: "Filters" }).getByRole("button", { name: "View data" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.locator("tbody tr")).toHaveCount(6);
    await expect(dialog.getByRole("columnheader", { name: /^High\+ open packs/ })).toBeVisible();
  });

  test("the open row says an agent's standing in plain words, with the terms explained", async ({ page }) => {
    await page.goto("/ui/repos?open=forge");
    const panel = page.getByRole("region", { name: "Repo", exact: true });
    await expect(panel.getByRole("img", { name: "30 of 30 merges in a row without harm" })).toBeVisible();
    await expect(panel).toContainText("1 later fix waits for a person's label");
    await expect(panel.getByRole("img", { name: /^To do 6, In flight 1, Unverified 2, Resolved 14/ })).toBeVisible();
    await panel.getByRole("button", { name: "About fixes coming back" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "whether this agent's fixes stay fixed" })).toBeVisible();
  });

  test("a repo's page shows how its findings and open packs moved, and how long a pull request has sat", async ({ page }) => {
    await page.goto("/ui/repos/forge");
    await expect(page.getByRole("img", { name: /^Findings in forge per run by severity, over the last 10 runs: 37 at the first, 14 at the newest/ })).toBeVisible();
    await expect(page.getByRole("img", { name: /^Open packs in forge per night, over the last 30 nights/ })).toBeVisible();
    const nights = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Open packs per night" }) });
    await nights.getByRole("button", { name: "View data" }).click();
    await expect(page.getByRole("dialog").locator("tbody tr")).toHaveCount(30);
    await page.keyboard.press("Escape");
    await expect(page.getByRole("img", { name: /^To do 6, In flight 1, Unverified 2, Resolved 14/ })).toBeVisible();
    const prs = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Open pull requests" }) });
    await expect(prs.locator("tbody tr").first()).toContainText("6d");
    await prs.getByRole("button", { name: "About idle" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "Days since the pull request last changed" })).toBeVisible();
    await expect(page.getByRole("img", { name: "Level 3 of 4: Tested" })).toBeVisible();
  });

  test("a repo's trend that can't be read says so, and the page stands", async ({ page, api }) => {
    api.answer("/audit/work/history.json", { status: 500, json: { detail: "down" } });
    await page.goto("/ui/repos/forge");
    await expect(page.getByText(/^Could not load the trend/)).toBeVisible();
    await expect(page.getByRole("link", { name: "all packs" })).toBeVisible();
  });

  test("a repo's page links its work with the repo as the filter", async ({ page }) => {
    await page.goto("/ui/repos/forge");
    await expect(page.getByRole("heading", { name: "forge" })).toBeVisible();
    await expect(page.getByRole("link", { name: "all packs" })).toHaveAttribute("href", "/ui/work?repo=forge");
    await expect(page.getByRole("link", { name: "all findings" })).toHaveAttribute("href", "/ui/findings?repo=forge");
    await expect(page.getByRole("link", { name: "Back off between retries" })).toHaveAttribute("href", "/ui/packs/pack-forge-0001");
    await expect(page.getByRole("link", { name: "Wiki", exact: true }).last()).toHaveAttribute("href", "/ui/wiki/forge");
    await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Repos" }).click();
    await expect(page).toHaveURL(/\/ui\/repos$/);
  });

  test("an unknown repo says so", async ({ page, api }) => {
    api.answer("/audit/repos/nope/page.json", { status: 404, json: { detail: "No enabled repo named 'nope'." } });
    await page.goto("/ui/repos/nope");
    await expect(page.getByRole("alert").filter({ hasText: "No enabled repo named" })).toBeVisible();
  });
});

test.describe("Pull requests", () => {
  test("those that need only the owner's word come first, with the steps, and what the others miss", async ({ page, api }) => {
    await page.goto("/ui/prs");
    const ready = page.locator("section.card").filter({ has: page.getByRole("heading", { name: /^Ready for you to approve/ }) });
    await expect(ready.getByRole("heading").first()).toHaveText("Ready for you to approve (2)");
    const first = ready.locator("tbody tr").first();
    await expect(first.getByRole("link", { name: "lantern#210" })).toHaveAttribute("href", "https://github.com/acme/lantern/pull/210");
    await expect(first).toContainText("touches-security");
    await expect(first.getByRole("listitem")).toHaveText(["Read the change.", "On GitHub, press Ready for review.", /^Take needs-human off, and add hold-lifted/, "Last, add approved-to-land."]);
    await expect(ready.locator("tbody tr").nth(1)).toContainText("cursor:grok-demo: corrected, 3 findings, 2 fixed");
    await expect(ready.locator("tbody tr").nth(1)).toContainText("a file with a code owner");
    await expect(ready).toContainText("The 3 other held ones still miss:");
    await expect(ready.getByText("2 the pre-merge review of its newest commit (1 nothing else)")).toBeVisible();
    await expect(ready).toContainText("Approved while needs-human was still on?");
    await expect(ready.getByRole("button", { name: /approve|hold|label/i })).toHaveCount(0); // it reads, the owner acts on GitHub
    await page.getByRole("combobox", { name: "Repo" }).selectOption("forge");
    await expect(page.getByRole("heading", { name: "Ready for you to approve (1)" })).toBeVisible();
    await expect(ready).not.toContainText("still miss");
    expect(api.sent).toEqual([]);
  });

  test("a repo GitHub wouldn't show is named on the approval list", async ({ page, api }) => {
    api.answer("/audit/prs/approvals.json", { json: { ...fixture<object>("review/approvals.json"), ready: [], held: [], unheld: [], missing: [], unread: [{ repo: "harbour", why: "GitHub couldn't be read" }] } });
    await page.goto("/ui/prs");
    await expect(page.getByText("Not read: harbour (GitHub couldn't be read)")).toBeVisible();
    await expect(page.getByText("None right now.")).toBeVisible();
  });

  test("the state buttons count and filter, within the chosen repo", async ({ page }) => {
    await page.goto("/ui/prs");
    await expect(rows(page)).toHaveCount(8);
    await page.getByRole("button", { name: "Blocked 2" }).click();
    await expect(rows(page)).toHaveCount(2);
    await page.getByRole("combobox", { name: "Repo" }).selectOption("forge");
    await expect(page).toHaveURL(/state=blocked&repo=forge$/);
    await expect(rows(page)).toHaveCount(1);
    await expect(page.getByRole("button", { name: "Ready 1" })).toBeVisible();
    await page.reload();
    await expect(rows(page)).toHaveCount(1);
  });

  test("the states are one bar, and what holds up what is drawn with a link on each open pull request", async ({ page }) => {
    await page.goto("/ui/prs");
    await expect(page.getByRole("img", { name: "Blocked 2, Waiting 1, Checks or review 1, Ready 3, Drafts 1" })).toBeVisible();
    const drawing = page.getByRole("group", { name: /^What holds up what:/ });
    await expect(drawing).toHaveAccessibleName(/forge#12 holds up harbour#31/);
    await expect(drawing).toHaveAccessibleName(/orchard#5 holds up meadow#3 \(the suggested link to cut\)/);
    await expect(drawing.locator("path.cut")).toHaveCount(1);
    const node = drawing.getByRole("link", { name: /^forge#12/ });
    await node.focus(); // the keyboard reaches a box
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/open=forge%2312$/);
    await expect(page.getByRole("region", { name: "Pull request" })).toContainText("Queue keeps its place after a restart");
    await page.keyboard.press("Escape");
    await expect(drawing.getByRole("link", { name: /^meadow#3/ })).toHaveAttribute("href", "https://github.com/example/meadow/issues/3"); // an issue's page is on GitHub
    await page.getByRole("combobox", { name: "Repo" }).selectOption("forge");
    await expect(page.getByRole("img", { name: "Blocked 1, Waiting 0, Checks or review 0, Ready 1, Drafts 0" })).toBeVisible();
    await expect(drawing).not.toHaveAccessibleName(/meadow/); // another repo's circle is not this repo's
  });

  test("the words on the queue are explained", async ({ page }) => {
    await page.goto("/ui/prs");
    await page.getByRole("button", { name: "About clear these first (p0)" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^An open pull request or issue that holds up work in another repo/ })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("columnheader", { name: /^State/ }).getByRole("button", { name: /^About/ }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /Stacked:.*Wrong base:.*Behind:/ })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.getByRole("columnheader", { name: /^Idle/ }).getByRole("button", { name: /^About/ }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: "at 14 days or more" })).toBeVisible();
  });

  test("a link that isn't https is plain text", async ({ page }) => {
    await page.goto("/ui/prs?open=lantern%237");
    const panel = page.getByRole("region", { name: "Pull request" });
    await expect(panel).toContainText("2 failing: lint, unit tests");
    await expect(panel.getByRole("link", { name: "2 failing" })).toHaveCount(0);
    expect(await page.locator('a[href^="javascript"]').count()).toBe(0);
    await expect(panel.getByRole("link", { name: "On GitHub" })).toHaveAttribute("href", "/ui/prs?open=lantern%237");
  });

  test("what it holds up leads to that pull request", async ({ page }) => {
    await page.goto("/ui/prs?open=forge%2312");
    const panel = page.getByRole("region", { name: "Pull request" });
    await panel.getByRole("link", { name: "harbour#31" }).click();
    await expect(panel.getByRole("heading", { name: "Read the queue through the new client" })).toBeVisible();
    await page.goto("/ui/prs?state=p0&open=forge%2312");
    await panel.getByRole("link", { name: "harbour#31" }).click();
    await expect(page).toHaveURL(/state=p0&open=harbour%2331$/); // the list keeps its filter
  });

  test("refresh asks for the token once, then reads the list again; a failure keeps the page", async ({ page, api }) => {
    api.answer("/audit/prs/refresh", { status: 401, json: { detail: "token needed" } });
    await page.goto("/ui/prs");
    await page.getByRole("button", { name: "Refresh now" }).click();
    await page.getByLabel("API token or auth code").fill("example");
    api.answer("/audit/prs/refresh", { status: 503, json: { detail: "GitHub is not reachable" } });
    await page.getByRole("button", { name: "Continue" }).click();
    await expect(page.getByText("GitHub is not reachable")).toBeVisible();
    await expect(rows(page)).toHaveCount(8);
    const reads = () => api.calls.filter((c) => c === "GET /audit/prs.json").length;
    const before = reads();
    api.answer("/audit/prs/refresh", { json: fixture("review/prs.json") });
    await page.getByRole("button", { name: "Refresh now" }).click();
    await expect.poll(reads).toBe(before + 1);
  });

  test("a repo whose issues can't be read is named in plain words, not as an error", async ({ page, api }) => {
    api.answer("/audit/prs.json", { json: { ...fixture<object>("review/prs.json"), issues_unread: ["harbour", "lantern"] } });
    await page.goto("/ui/prs");
    await expect(page.getByText("Issues not read in harbour, lantern:")).toBeVisible();
    await expect(page.getByText("Not read:")).toHaveCount(0);
    await expect(rows(page)).toHaveCount(8);
  });

  test("before the first read it says how to get one", async ({ page, api }) => {
    api.answer("/audit/prs.json", { status: 404, json: { detail: "No PR intel yet: run `ai-audit pr-intel`" } });
    await page.goto("/ui/prs");
    await expect(page.getByRole("alert").filter({ hasText: "No PR intel yet" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Refresh now" })).toBeEnabled();
  });
});

test.describe("PR fixes", () => {
  test("say whether each session unblocked its PR, and why a blocked one has no session", async ({ page }) => {
    await page.clock.setFixedTime(new Date("2026-01-10T12:00:00Z"));
    await page.goto("/ui/prs/fixes");
    const rows = page.locator("#fixes tbody tr");
    await expect(rows).toHaveCount(4);
    await expect(rows.nth(0)).toContainText("waiting for CI");
    await expect(rows.nth(1)).toContainText("merge conflict");
    await expect(rows.nth(1)).toContainText("unblocked");
    await expect(rows.nth(1).getByRole("link")).toHaveAttribute("href", "https://github.com/acme/lantern/pull/210");
    await expect(rows.nth(2)).toContainText("still blocked");
    await expect(rows.nth(3)).toContainText("plan"); // a plan-billed session is no money spent
    await expect(page.locator("#agents > div").nth(0)).toContainText("1 of 2 worked · 50%");
    await expect(page.locator("#waiting")).toContainText("harbour#77");
    const bots = page.locator("#crew tbody tr");
    await expect(bots).toHaveCount(5);
    await expect(bots.nth(1)).toContainText("Red CI bot");
    await expect(bots.nth(2)).toContainText("off");
    await expect(bots.nth(3)).toContainText("2 (1 merged)");
    await expect(bots.nth(4)).toContainText("9 (1 closable)");
    await expect(page.locator("#waiting")).toContainText("rank pr for MEDIUM");
  });

  test("draw how the sessions ended and each agent's share that worked, with the table behind View data", async ({ page }) => {
    await page.goto("/ui/prs/fixes");
    const ended = page.locator("#pr-fixes section.card").filter({ has: page.getByRole("heading", { name: "How the sessions ended", exact: true }) });
    await expect(ended.getByRole("img", { name: "unblocked 2, still blocked 1, needs a person 0, session failed 0, waiting for CI 1, PR closed or not recorded 0" })).toBeVisible();
    const worked = page.locator("#pr-fixes section.card").filter({ has: page.getByRole("heading", { name: "Worked, by agent", exact: true }) });
    await expect(worked.getByRole("img", { name: "1 of 2 sessions worked" })).toBeVisible();
    await expect(worked.locator("table")).toHaveCount(0);
    await worked.getByRole("button", { name: "View data" }).click();
    const window = page.getByRole("dialog", { name: "PR fix sessions by agent" });
    await expect(window.locator("tbody tr")).toHaveCount(2);
    await expect(window.getByRole("row").filter({ hasText: "claude-code:claude-sonnet-5.5" })).toContainText("50%");
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "About cleanup crew" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^The bots that each work one kind of agent pull request/ })).toBeVisible();
    await page.keyboard.press("Escape");
    await page.locator("#fixes").getByRole("button", { name: "About result" }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /Needs a person: The session could not fix the pull request/ })).toBeVisible();
  });

  test("filter by agent and result, in the address", async ({ page }) => {
    await page.goto("/ui/prs/fixes");
    const asked = page.waitForRequest((r) => r.url().includes("/audit/prs/fixes.json") && r.url().includes("outcome=still_blocked"));
    await page.getByRole("combobox", { name: "Result" }).selectOption("still_blocked");
    await asked;
    await expect(page).toHaveURL(/outcome=still_blocked/);
    await page.getByRole("combobox", { name: "Agent" }).selectOption("fix-loop:grok-4.7");
    await expect(page).toHaveURL(/agent=fix-loop/);
  });
});

test.describe("Agent PRs", () => {
  const card = (page: import("@playwright/test").Page, title: string) =>
    page.locator("#agent-prs section.card").filter({ has: page.getByRole("heading", { name: title, exact: true }) });

  test("credit an agent only where the server does, and link a PR only over https", async ({ page }) => {
    await page.clock.setFixedTime(new Date("2026-01-10T12:00:00Z"));
    await page.goto("/ui/prs/agents");
    const prs = page.locator("#prs tbody tr");
    await expect(prs.nth(0)).toContainText("claimed by claude-code:sonnet-demo, not verified");
    await expect(prs.nth(1)).toContainText("harbour#199");
    await expect(prs.nth(1).getByRole("link")).toHaveCount(0); // its stored URL is a javascript: one
    await expect(prs.nth(2).getByRole("link")).toHaveAttribute("href", "https://github.com/acme/lantern/pull/198");
    await expect(prs.nth(3)).toContainText("revert deadbeef fix cafe1234");
    await expect(prs.nth(5)).toContainText("no mirror");
    await card(page, "Agent PRs").getByRole("button", { name: "Next page" }).click();
    await expect(page).toHaveURL(/\?prs=10$/);
  });

  test("draw who is credited and the merges per week, from the PRs the report lists", async ({ page, api }) => {
    await page.goto("/ui/prs/agents");
    const prs = card(page, "Agent PRs");
    await expect(prs.getByRole("img", { name: "verified 22, not verified 4, before the record 4, not yet in the mirror 0" })).toBeVisible();
    await expect(prs.getByRole("img", { name: /^Agent PRs merged per week over 2 weeks, stacked by the agent the server credits/ })).toBeVisible();
    await expect(prs.getByRole("img", { name: "Merged agent PRs per week that were later reverted or fixed forward" })).toBeVisible();
    await prs.getByRole("button", { name: "View data", exact: true }).click();
    const window = page.getByRole("dialog", { name: "Agent PRs merged per week" });
    await expect(window.locator("tbody tr")).toHaveCount(2);
    const week = window.getByRole("row").filter({ hasText: "2026-01-05" });
    await expect(week.getByRole("cell")).toHaveText(["2026-01-05", "6", "12", "7", "25", "1", "2", "11"]); // opus, sonnet, not verified, merged, reverted, fixed forward, still maturing
    await page.keyboard.press("Escape");
    await prs.getByRole("button", { name: "About agent", exact: true }).click();
    await expect(page.getByRole("tooltip").filter({ hasText: /^A pull request whose exact diff the server saw pass/ })).toBeVisible();
    // a list shorter than the count says the weeks are partial
    const activity = fixture<{ agent_prs: { merged: number } }>("trust/activity.json");
    activity.agent_prs.merged = 90;
    api.answer("/audit/trust/activity.json", { json: activity });
    await page.reload();
    await expect(prs).toContainText("Only the newest 30 of 90 merged PRs are listed, so older weeks are missing or short.");
  });

  test("the PRs agents registered, and the line that registers one", async ({ page }) => {
    await page.goto("/ui/prs/agents");
    const opened = card(page, "PRs opened");
    await expect(opened).toContainText("lantern#210");
    await expect(opened).toContainText("cursor:grok-4.7");
    await expect(opened).toContainText("feature");
    await expect(opened).toContainText("1 later call was logged");
    const copy = opened.getByRole("button", { name: "Copy the instruction" });
    await expect(copy).toBeDisabled();
    await opened.getByLabel("Repo").fill("lantern");
    await opened.getByLabel("PR number").fill("210");
    await copy.click();
    await expect(opened.getByLabel("Agent instruction")).toHaveValue(/format=text/);
    await opened.getByText("What the agent will read").click();
    await expect(opened.getByLabel("Full instructions")).toHaveValue(/does not change merge trust/);
  });

  test("the pre-merge audit trial: both groups, a verdict that admits chance, and the line that fetches a PR's findings", async ({ page, api }) => {
    await page.goto("/ui/prs/agents");
    const trial = card(page, "Audit before merging");
    await expect(trial).toContainText("Audited before merging");
    await expect(trial).toContainText("2.34");
    await expect(trial).toContainText("between -62% and +31%. That could still be chance.");
    await expect(trial).toContainText("27 fixed, 11 dismissed, 6 not answered");
    await trial.getByLabel("Repo").fill("lantern");
    await trial.getByLabel("PR number").fill("210");
    await trial.getByRole("button", { name: "Copy the instruction" }).click();
    await expect(trial.getByLabel("Agent instruction")).toHaveValue(/prs\/audit\/handoff.*format=text/);
    const early = fixture<{ enabled: boolean; change: number | null; change_low: number | null; change_high: number | null; arms: { per_1000_lines: number | null }[] }>("review/pr-audit.json");
    Object.assign(early, { enabled: false, change: null, change_low: null, change_high: null });
    early.arms.forEach((a) => { a.per_1000_lines = null; });
    api.answer("/audit/prs/audit.json", { json: early });
    await page.reload();
    await expect(trial).toContainText("Too few merged PRs in both groups to compare yet.");
    await expect(trial).toContainText("The trial is off");
  });

  test("a tab of Pull requests: the open queue doesn't read them, and a failed read says why", async ({ page, api }) => {
    api.answer("/audit/trust/activity.json", { status: 500, json: { detail: "bad file" } });
    await page.goto("/ui/prs");
    await expect(rows(page)).toHaveCount(8);
    await expect(page.locator("#agent-prs")).toHaveCount(0);
    await page.locator("nav.subnav").getByRole("link", { name: "Agent PRs" }).click();
    await expect(page).toHaveURL(/\/ui\/prs\/agents$/);
    await expect(page.locator("#agent-prs")).toContainText("500 bad file");
  });
});

test.describe("Wiki", () => {
  test("a repo's address leads to its first page; one without a wiki says why", async ({ page }) => {
    await page.goto("/ui/wiki/forge");
    await expect(page).toHaveURL(/\/ui\/wiki\/forge\/overview$/);
    await expect(page.getByRole("heading", { name: "forge", level: 1 })).toBeVisible();
    await page.goto("/ui/wiki/orchard");
    await expect(page.getByText("no Python, JS or TS source")).toBeVisible();
  });

  test("a page has its neighbours, its citations and its sections' links", async ({ page }) => {
    await page.goto("/ui/wiki/forge/overview");
    await expect(page.getByRole("navigation", { name: "Breadcrumb" })).toContainText("Wikiforge" + "Overview");
    await expect(page.getByRole("complementary", { name: "Pages" }).getByRole("link", { name: "Overview" })).toHaveAttribute("aria-current", "page");
    await expect(page.getByRole("link", { name: "forge/queue.py:L12-L40" })).toHaveAttribute("href", /^https:\/\/github\.com\/example\/forge\/blob\//);
    await page.getByRole("link", { name: "how it stores them" }).click();
    await expect(page.getByRole("heading", { name: "Storage" })).toBeInViewport();
    await page.getByText("1 claim dropped").click();
    await expect(page.getByText("The worker retries five times.")).toBeVisible();
  });

  test("a link to a section opens at that section", async ({ page }) => {
    await page.goto("/ui/wiki/forge/overview#storage");
    await expect(page.getByRole("heading", { name: "Storage" })).toBeInViewport();
  });

  test("search is in the address, and its failure leaves the list alone", async ({ page, api }) => {
    await page.goto("/ui/wiki");
    await page.getByLabel("Search the wiki").fill("queue");
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/\?q=queue$/);
    await expect(page.getByRole("link", { name: /Storage/ })).toHaveAttribute("href", "/ui/wiki/forge/overview#storage");
    api.answer("/audit/wiki/search.json", { status: 502, json: { detail: "the search service is down" } });
    await page.reload();
    await expect(page.getByText("the search service is down")).toBeVisible();
    await expect(page.getByRole("cell", { name: "harbour" })).toBeVisible();
  });

  test("asking keeps the answer, and a bug in it is filed with the exchange", async ({ page, api }) => {
    api.answer("/audit/wiki/forge/ask", { json: {
      status: "answered", repo: "forge", question: "q", answer_md: "It **queues**.", dropped_claims: [{ claim: "x" }], citations: {}, model: "a-model",
      cost_usd: 0.004, truncated: false, source_sha: "1a2b", answer_html: '<p>It <strong>queues</strong>.</p><ul><li>First <a href="https://example.org/a">a.py:L1</a> then</li></ul>',
    } });
    api.answer("/audit/wiki/forge/report", { json: { id: "pack-forge-9", status: "open", created: true, url: "/ui/packs/pack-forge-9" } });
    await page.goto("/ui/wiki/forge/overview");
    await page.getByRole("button", { name: "Ask this repo…" }).click();
    const dialog = page.getByRole("dialog", { name: "Ask forge" });
    await dialog.getByLabel("Question").fill("How are builds ordered?");
    await page.keyboard.press("Control+Enter");
    await expect(dialog).toContainText("It queues.");
    await expect(dialog).toContainText("a-model · $0.004 · 1 claim removed by the citation check");
    await expect(dialog.getByRole("link", { name: "a.py:L1" })).toHaveCSS("display", "inline"); // not the page list's style
    await expect(dialog.getByRole("list")).toHaveCSS("list-style-type", "disc");
    const box = (await dialog.boundingBox())!;
    await page.mouse.click(box.x + 5, box.y + 5); // its own padding is not the backdrop
    await expect(dialog).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await page.getByRole("button", { name: "Ask this repo…" }).click();
    await expect(dialog).toContainText("It queues.");
    await dialog.getByRole("button", { name: /Report a bug/ }).click();
    await dialog.getByLabel(/What is the bug/).fill("Order is wrong");
    await dialog.getByRole("button", { name: "File it" }).click();
    await expect(dialog.getByRole("link", { name: "pack-forge-9" })).toHaveAttribute("href", "/ui/packs/pack-forge-9");
    expect(api.sent).toEqual([
      { question: "How are builds ordered?" },
      { question: "How are builds ordered?", answer_md: "It **queues**.", source_sha: "1a2b", note: "Order is wrong" },
    ]);
  });

  test("a question the model declined shows why", async ({ page, api }) => {
    api.answer("/audit/wiki/forge/ask", { json: { status: "refused", repo: "forge", question: "q", answer_md: "", model: "a-model", cost_usd: 0, error: "try rephrasing the question", source_sha: null, answer_html: "" } });
    await page.goto("/ui/wiki/forge/overview");
    await page.getByRole("button", { name: "Ask this repo…" }).click();
    await page.getByLabel("Question").fill("?");
    await page.getByRole("button", { name: "Ask", exact: true }).click();
    await expect(page.getByText("try rephrasing the question")).toBeVisible();
    await expect(page.getByRole("button", { name: /Report a bug/ })).toHaveCount(0);
  });

  test("regenerate runs one at a time, says why it was refused, and is off while paused", async ({ page, api }) => {
    const button = page.getByRole("button", { name: "Regenerate" });
    api.answer("/audit/wiki/forge/regenerate", { status: 409, json: { detail: "A wiki refresh is already running." } });
    await page.goto("/ui/wiki/forge/overview");
    await expect(page.getByText("rebuilt overview, $0.42")).toBeVisible();
    await button.click();
    await expect(page.getByText("A wiki refresh is already running.")).toBeVisible();
    api.answer("/audit/wiki/forge/regenerate", { status: 202, json: { repo: "forge", force: false, status: "started" } });
    api.answer("/audit/wiki/forge/refresh.json", { json: { running: true, paused: null, last: null } });
    await button.click();
    await expect(button).toBeDisabled();
    await expect(page.getByText("A wiki refresh is running")).toBeVisible();
    api.answer("/audit/wiki/forge/refresh.json", { json: { running: false, paused: "paused on purpose", last: null } });
    await page.reload();
    await expect(page.getByText("Refreshes are paused")).toBeVisible();
    await expect(button).toBeDisabled();
  });

  test("a regenerate that rebuilt nothing says why", async ({ page, api }) => {
    api.answer("/audit/wiki/forge/refresh.json", { json: { running: false, paused: null, last: { finished_at: "2026-01-20T05:10:00+00:00", pages_written: [], not_rebuilt: ["failed: interfaces"], cost_usd: 0.1 } } });
    await page.goto("/ui/wiki/forge/overview");
    await expect(page.getByText("nothing rebuilt; failed: interfaces, $0.10")).toBeVisible();
  });

  test("the page stands when the refresh status can't be read", async ({ page, api }) => {
    api.answer("/audit/wiki/forge/refresh.json", { status: 500, json: { detail: "no" } });
    await page.goto("/ui/wiki/forge/overview");
    await expect(page.getByText("forge keeps a queue of builds")).toBeVisible();
    await expect(page.getByRole("button", { name: "Regenerate" })).toBeEnabled();
  });
});

test("a report is rendered under Runs", async ({ page }) => {
  await page.goto("/ui/reports/nightly_repo_report.md#what-changed");
  await expect(page.getByRole("cell", { name: "harbour" })).toBeVisible();
  await expect(page.getByRole("heading", { name: "What changed" })).toBeInViewport();
  await page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link", { name: "Runs" }).click();
  await expect(page).toHaveURL(/\/ui\/runs$/);
});

test("the MCP page names the address and which tools change state", async ({ page }) => {
  await page.goto("/ui/mcp");
  await expect(page.getByLabel("Server address")).toHaveValue("https://audit.example.org/mcp");
  await expect(page.locator("#pack-set-status")).toContainText("changes state");
  await expect(page.locator("#packs-list")).toContainText("read-only");
  await expect(page.locator("#packs-list")).toContainText("limit");
});

for (const path of ["/", "/ui/repos", "/ui/repos/forge", "/ui/prs", "/ui/prs?open=forge%2312", "/ui/wiki?q=queue", "/ui/wiki/forge/overview", "/ui/reports/nightly_repo_report.md", "/ui/mcp"]) {
  test(`${path} fits a phone`, async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 800 });
    await page.goto(path);
    await expect(page.locator("main .card").first()).toBeVisible();
    await expect(page.getByText("Loading…")).toHaveCount(0);
    expect(await noSideScroll(page)).toBeLessThanOrEqual(0);
  });
}
