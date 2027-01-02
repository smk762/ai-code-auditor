import type { Page } from "@playwright/test";
import { expect, fixture, rows, test } from "./mock";

const APPROVE = "/audit/extraction/ext-0001/decision";
const CYCLE = "/audit/cycles/cyc-0002/decision";
const noSidewaysScroll = async (page: Page) =>
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);

test.describe("violations", () => {
  test("a rule filter goes in the address, and a violation leads to its pack and repo", async ({ page, api }) => {
    await page.goto("/ui/architecture");
    await expect(page.getByRole("row")).toHaveCount(5);
    await expect(page.getByRole("link", { name: "pack claimed" })).toHaveAttribute("href", "/ui/packs/pack-forge-arch-2");
    await page.getByRole("button", { name: "ui in worker" }).click();
    await expect(page).toHaveURL(/\?rule=ui_in_worker$/);
    await expect(page.getByRole("row")).toHaveCount(3);
    await expect(page.getByRole("button", { name: "ui in worker" })).toHaveAttribute("aria-pressed", "true");
    await page.getByRole("button", { name: "Show all 4" }).click();
    await expect(page.getByRole("row")).toHaveCount(5);
    expect(api.calls.filter((c) => /architecture\.json|extraction|cycles|patterns/.test(c))).toEqual([]);
  });

  test("an old anchor or filter leads to the page that has that part now", async ({ page }) => {
    for (const [from, to] of [["#cycles", /\/ui\/architecture\/cycles$/], ["#proposals", /\/patterns$/], ["?view=approved#extraction", /\/extraction\?view=approved$/]] as const) {
      await page.goto("about:blank");
      await page.goto(`/ui/architecture${from}`);
      await expect(page).toHaveURL(to);
    }
  });

  test("the counts by rule and by repo are bars, with their numbers behind View data", async ({ page }) => {
    await page.goto("/ui/architecture");
    const byRepo = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "By repo" }) });
    await expect(byRepo.getByRole("button", { name: "harbour" })).toBeVisible();
    await byRepo.getByRole("button", { name: "View data" }).click();
    await expect(page).toHaveURL(/data=repos/);
    await expect(page.getByRole("dialog").getByRole("row")).toHaveCount(4);
    // the bars' names are styled as links; the window's own buttons, which sit inside the same card, are not
    await expect(page.getByRole("dialog").getByRole("button", { name: "CSV" })).toHaveCSS("text-decoration-line", "none");
    await expect(page.getByRole("dialog").getByRole("button", { name: "CSV" })).not.toHaveCSS("border-top-width", "0px");
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "About rule" }).first().focus();
    await expect(page.getByRole("tooltip").filter({ hasText: "architecture rules file" }).first()).toBeVisible();
  });

  test("no report yet is said, not shown as no violations", async ({ page, api }) => {
    api.answer("/audit/architecture/violations.json", { json: { source: null, generated_at: null, violations: [], total: 0, by_rule: {}, by_repo: {}, filters: {} } });
    await page.goto("/ui/architecture");
    await expect(page.getByText("No architecture report yet")).toBeVisible();
  });
});

test("patterns: the proposals and their counts", async ({ page }) => {
  await page.goto("/ui/architecture/patterns");
  await expect(page.getByText("3 proposals")).toBeVisible();
  await expect(page.getByRole("img", { name: "pending 2, approved 1" })).toBeVisible();
  await expect(page.getByRole("cell", { name: "retry_with_backoff" })).toBeVisible();
});

test.describe("extraction", () => {
  test("a decision sends the ticked copies once, says what it wrote, and leads to the next one", async ({ page, api }) => {
    await page.goto("/ui/architecture/extraction");
    await rows(page).first().getByRole("link").click();
    const panel = page.getByRole("region", { name: "Candidate" });
    await expect(panel.getByRole("checkbox")).toHaveCount(3);
    await expect(panel.getByRole("checkbox", { name: /tests\/helpers\.py/ })).not.toBeChecked();
    await panel.getByLabel("Module (optional)").fill(" keystone.text ");
    await panel.getByLabel("Note for the agent").fill("Keep the accents.");
    api.answer(APPROVE, { json: { id: "ext-0001", decision: "approved", pack_id: "pack-ext-0001", status: "open", left: 2, copies: 2, done: false } });
    await panel.getByRole("button", { name: "Approve" }).dblclick();
    await expect(panel.getByRole("status").filter({ hasText: "Approved: pack" })).toContainText("2 of 2 copies left");
    expect(api.sent).toEqual([{
      status: "approved", units: ["forge:forge/util.py:slugify", "kiln:app/helpers.py:slugify"],
      target_repo: "keystone", target_module: "keystone.text", note: "Keep the accents.",
    }]);
    await panel.getByRole("button", { name: "Next one" }).click();
    await expect(panel.getByRole("heading", { name: /read_manifest/ })).toBeVisible();
  });

  test("approving with nothing ticked is refused here, and a refused save keeps the form", async ({ page, api }) => {
    await page.goto("/ui/architecture/extraction/ext-0001");
    await page.getByRole("checkbox", { name: /forge\/util\.py/ }).uncheck();
    await page.getByRole("checkbox", { name: /app\/helpers\.py/ }).uncheck();
    await page.getByRole("button", { name: "Approve" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "Tick at least one copy" })).toBeVisible();
    expect(api.sent).toEqual([]);
    await page.getByLabel("Note for the agent").fill("half a thought");
    api.answer(APPROVE, { status: 409, json: { detail: "pack-ext-0001 is claimed" } });
    await page.getByRole("button", { name: "Dismiss" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "Not saved: 409 pack-ext-0001 is claimed" })).toBeVisible();
    await expect(page.getByLabel("Note for the agent")).toHaveValue("half a thought");
    await expect(page.getByRole("button", { name: "Dismiss" })).toBeEnabled();
  });

  test("a decision without a token asks for one, and cancelling changes nothing", async ({ page, api }) => {
    api.answer(APPROVE, { status: 401, json: { detail: "no token" } });
    await page.goto("/ui/architecture/extraction/ext-0001");
    await page.getByRole("button", { name: "Dismiss" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();
    await expect(page.getByRole("alert").filter({ hasText: "no token given" })).toBeVisible();
    expect(api.calls.filter((c) => c.startsWith("POST"))).toHaveLength(1);
  });

  test("Escape in a field keeps the panel and what was typed", async ({ page }) => {
    await page.goto("/ui/architecture/extraction?open=ext-0001");
    const note = page.getByLabel("Note for the agent");
    await note.fill("jk half a thought");
    await note.press("Escape");
    await expect(note).toHaveValue("jk half a thought");
    await page.keyboard.press("Escape");
    await expect(note).toBeHidden();
  });

  test("an approved candidate shows each copy's progress and hands its open pack to an agent", async ({ page, api }) => {
    await page.goto("/ui/architecture/extraction?view=approved");
    await expect(rows(page)).toHaveCount(2);
    await expect(rows(page).first()).toContainText("1 of 2 left");
    await rows(page).first().getByRole("link").first().click();
    const panel = page.getByRole("region", { name: "Candidate" });
    await expect(panel.getByRole("listitem").filter({ hasText: "gone" })).toHaveCount(1);
    await panel.getByRole("button", { name: "Copy agent instruction" }).click();
    await expect(panel.getByLabel("Agent instruction")).toHaveValue(/curl -s .*work\/handoff/);
    expect(api.calls).toContain("GET /audit/work/handoff?ids=pack-ext-0020&repo=keystone");
    await page.keyboard.press("j"); // the next one's pack is someone's work already
    await expect(panel.getByText("could not be read")).toBeVisible();
    await expect(panel.getByRole("button", { name: "Copy agent instruction" })).toHaveCount(0);
    await expect(panel.getByRole("button", { name: "Withdraw" })).toBeVisible();
  });

  test("copy risk is drawn with its parts, and the decisions and repos are charts", async ({ page }) => {
    await page.goto("/ui/architecture/extraction");
    await expect(page.getByRole("img", { name: "To decide 8, Approved 2, Dismissed 1" })).toBeVisible();
    await expect(rows(page).first().getByRole("img", { name: "Copy risk 0.88 of 1" })).toBeVisible();
    await expect(rows(page).first()).toContainText("3 copies · churn 0.40 · 1 agent PR");
    await page.getByRole("button", { name: "View data" }).click();
    await expect(page.getByRole("dialog").getByRole("row").nth(1)).toContainText("beacon");
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "About copy risk" }).focus();
    await expect(page.getByRole("tooltip").filter({ hasText: "copy the duplicated logic again" })).toBeVisible();
    await page.goto("/ui/architecture/extraction?view=approved");
    await expect(rows(page).first().getByRole("img", { name: "1 of 2 copies replaced" })).toBeVisible();
  });

  test("a dismissed candidate can be restored", async ({ page, api }) => {
    api.answer("/audit/extraction/ext-0030/decision", { json: { id: "ext-0030", decision: null, pack_status: null } });
    await page.goto("/ui/architecture/extraction?view=dismissed&open=ext-0030");
    await page.getByRole("button", { name: "Restore" }).click();
    await expect(page.getByText("ext-0030 is a proposal again")).toBeVisible();
    expect(api.calls).toContain("DELETE /audit/extraction/ext-0030/decision");
  });

  test("the buttons stay off until the page shows what was saved", async ({ page, api }) => {
    api.answer("/audit/extraction/ext-0030/decision", { json: { id: "ext-0030", decision: null, pack_status: null } });
    await page.goto("/ui/architecture/extraction/ext-0030");
    const restore = page.getByRole("button", { name: "Restore" });
    await expect(restore).toBeEnabled();
    let answer = () => {};
    const held = new Promise<void>((done) => { answer = done; });
    await page.route("**/audit/extraction/ext-0030", async (route) => { await held; await route.fallback(); });
    const reread = page.waitForRequest((r) => r.method() === "GET" && r.url().endsWith("/audit/extraction/ext-0030"));
    await restore.click();
    await reread;
    await expect(restore).toBeDisabled();
    answer();
    await expect(page.getByText("ext-0030 is a proposal again")).toBeVisible();
    expect(api.calls.filter((c) => c.startsWith("DELETE"))).toHaveLength(1);
  });

  test("withdrawing one the latest run doesn't report leaves nothing to act on", async ({ page, api }) => {
    await page.goto("/ui/architecture/extraction/ext-0030");
    await expect(page.getByRole("button", { name: "Restore" })).toBeVisible();
    api.answer("/audit/extraction/ext-0030/decision", { json: { id: "ext-0030", decision: null, pack_status: null } });
    api.answer("/audit/extraction/ext-0030", { status: 404, json: { detail: "gone" } });
    await page.getByRole("button", { name: "Restore" }).click();
    await expect(page.getByText("ext-0030 is withdrawn")).toBeVisible();
    await expect(page.getByRole("button", { name: "Restore" })).toHaveCount(0);
    await expect(page.getByText("Could not refresh")).toHaveCount(0);
  });

  test("an unreadable decisions file is said beside the list", async ({ page, api }) => {
    api.answer("/audit/extraction.json", { json: {
      found: true, generated_at: null, candidates: [], total: 0, views: { open: 0, approved: 0, dismissed: 0 }, by_repo: {},
      decisions_error: "bad JSON", candidates_error: "report cut short", filters: {},
    } });
    await page.goto("/ui/architecture/extraction");
    await expect(page.getByText("Decisions file unreadable: bad JSON")).toBeVisible();
    await expect(page.getByText("Candidates report: report cut short")).toBeVisible();
  });
});

test.describe("cycles", () => {
  test("only a fresh, confident proposal fills the note; another is taken by choice", async ({ page }) => {
    const note = page.getByLabel("What to move");
    await page.goto("/ui/architecture/cycles/cyc-0001");
    await expect(note).toHaveValue(/Move load_anvil/);
    await expect(page.getByText("Agent suggestion · high confidence")).toBeVisible();
    await page.goto("/ui/architecture/cycles/cyc-0002");
    await expect(page.getByText("Agent suggestion · medium confidence")).toBeVisible();
    await expect(note).toHaveValue("");
    await page.getByRole("button", { name: "Use agent's suggestion" }).click();
    await expect(note).toHaveValue(/Move load_tide/);
    for (const [id, says] of [["cyc-0003", "out of date"], ["cyc-0004", "suggests leaving it"]] as const) {
      await page.goto(`/ui/architecture/cycles/${id}`);
      await expect(page.getByText(`Agent suggestion · ${says}`)).toBeVisible();
      await expect(note).toHaveValue("");
      await expect(page.getByRole("button", { name: "Use agent's suggestion" })).toHaveCount(0);
    }
  });

  test("a person picks an agent and copies a line asking it to propose a fix; nothing is sent", async ({ page, api }) => {
    await page.goto("/ui/architecture/cycles/cyc-0005");
    const ask = page.getByRole("region", { name: "Request a proposed fix" });
    await ask.getByLabel("Investigating agent").selectOption({ label: "Grok 4.7 in Cursor" });
    await ask.getByRole("button", { name: "Request proposed fix" }).click();
    await expect(ask.getByLabel("Agent instruction")).toHaveValue(/cycles\/cyc-0005\/handoff\?agent=cursor%3Agrok-4\.7&format=text/);
    await expect(ask.getByText(/paste it into Grok 4\.7 in Cursor/i)).toBeVisible();
    expect(api.sent).toEqual([]);
    // the line names one agent, so picking another takes it away
    await ask.getByLabel("Investigating agent").selectOption({ label: "Claude Opus 5.6 in Claude Code" });
    await expect(ask.getByLabel("Agent instruction")).toHaveCount(0);
  });

  test("approving needs a note, and the agent's own words are not sent as a reason to dismiss", async ({ page, api }) => {
    api.answer(CYCLE, { json: { id: "cyc-0002", decision: "dismissed", pack_id: null, status: null } });
    await page.goto("/ui/architecture/cycles?open=cyc-0002");
    const panel = page.getByRole("region", { name: "Cycle" });
    await panel.getByRole("button", { name: "Approve" }).click();
    await expect(panel.getByRole("alert")).toContainText("Say what to move (20 characters or more)");
    expect(api.sent).toEqual([]);
    await panel.getByRole("button", { name: "Use agent's suggestion" }).click();
    await panel.getByRole("button", { name: "Dismiss" }).click();
    await expect(panel.getByText("Dismissed cyc-0002")).toBeVisible();
    expect(api.sent).toEqual([{ status: "dismissed", note: "" }]);
  });

  test("a cycle is drawn: the cut is marked, a lazy import dashed, an implicit one dotted, and the imports download", async ({ page }) => {
    await page.goto("/ui/architecture/cycles/cyc-0005");
    const graph = page.getByRole("img", { name: /^3 modules and the 3 imports between them/ });
    await expect(graph).toBeVisible();
    await expect(graph.locator(".module")).toHaveCount(3);
    await expect(graph.locator(".edge.cut.implicit")).toHaveCount(1);
    await expect(graph.locator(".edge.lazy")).toHaveCount(1);
    await expect(page.locator(".cycle-key")).toContainText("in the fewest cuts (a hint)");
    await expect(page.getByRole("listitem").filter({ hasText: "kiln/fire.py:8 → kiln/clay.py" })).toContainText("fewest cuts");
    await page.getByRole("button", { name: "View data" }).click();
    await expect(page.getByRole("dialog").getByRole("row")).toHaveCount(4);
    await expect(page.getByRole("dialog").getByRole("row").nth(1)).not.toContainText("yes");
    await expect(page.getByRole("dialog").getByRole("row").nth(3)).toContainText("yes");
  });

  test("a cycle of many modules is drawn with every name clear of the others and inside the drawing", async ({ page, api }) => {
    type Cycle = { members: string[]; edges: object[]; cuts: object[] };
    for (const n of [8, 24]) {
      const members = Array.from({ length: n }, (_, i) => `src/argus_lens/reconcile_${i}/openai_compat_${i}.py`);
      const edges = members.map((from, i) => ({ from, to: members[(i + 1) % n], names: ["load"], lazy: false, implicit: false, sites: [`${from}:${i + 1}`] }));
      api.answer("/audit/cycles/cyc-0005/proposal", { json: { ...fixture<Cycle>("structure/cycle-cyc-0005.json"), members, edges, cuts: [] } });
      await page.goto("/ui/architecture/cycles/cyc-0005");
      const graph = page.getByRole("img", { name: new RegExp(`^${n} modules and the ${n} imports between them`) });
      await expect(graph.locator(".module")).toHaveCount(n);
      const frame = await graph.evaluate((e) => { const b = e.getBoundingClientRect(); return { left: b.left, right: b.right }; });
      const names = await graph.locator(".module text").evaluateAll((els) => els.map((e) => { const b = e.getBoundingClientRect(); return { left: b.left, right: b.right, top: b.top, bottom: b.bottom }; }));
      for (const a of names) {
        expect(a.left, `${n} modules`).toBeGreaterThanOrEqual(frame.left - 0.5);
        expect(a.right, `${n} modules`).toBeLessThanOrEqual(frame.right + 0.5);
      }
      const over = names.flatMap((a, i) => names.slice(i + 1).filter((b) => a.left < b.right && b.left < a.right && a.top < b.bottom - 1 && b.top < a.bottom - 1));
      expect(over, `${n} modules`).toEqual([]);
    }
  });

  test("a cycle of more modules than a drawing can keep clear says so, and still lists its imports", async ({ page, api }) => {
    type Cycle = { members: string[]; edges: object[]; cuts: object[] };
    const members = Array.from({ length: 25 }, (_, i) => `pkg/part_${i}.py`);
    const edges = members.map((from, i) => ({ from, to: members[(i + 1) % 25], names: ["load"], lazy: false, implicit: false, sites: [`${from}:${i + 1}`] }));
    api.answer("/audit/cycles/cyc-0005/proposal", { json: { ...fixture<Cycle>("structure/cycle-cyc-0005.json"), members, edges, cuts: [] } });
    await page.goto("/ui/architecture/cycles/cyc-0005");
    await expect(page.getByText("This cycle has 25 modules, too many to draw clearly")).toBeVisible();
    await expect(page.locator(".cycle-graph")).toHaveCount(0);
    await expect(page.locator(".imports").getByRole("listitem")).toHaveCount(25);
  });

  test("the list charts cycles by repo and where the agents' proposals stand", async ({ page }) => {
    await page.goto("/ui/architecture/cycles");
    // signal has no cycle to decide in this list, and wasn't read whole: the chart says so rather than leave it looking clean
    await expect(page.getByText("The scan could not read all of signal: a count there may be short, or missing from this chart.")).toBeVisible();
    const proposals = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Proposals from agents" }) });
    await expect(proposals).toContainText("Ready to review");
    await expect(proposals).toContainText("No proposal");
    await page.getByRole("button", { name: "View data" }).click();
    await expect(page.getByRole("dialog").getByRole("row")).toHaveCount(6);
    await page.keyboard.press("Escape");
    await page.getByRole("button", { name: "About fewest cuts (hint)" }).focus();
    await expect(page.getByRole("tooltip").filter({ hasText: "A hint, not a fix" })).toBeVisible();
  });

  test("the list says what was not read, and filters by where the proposal stands", async ({ page }) => {
    await page.goto("/ui/architecture/cycles");
    await expect(page.getByText("not read whole: signal")).toBeVisible();
    await expect(rows(page)).toHaveCount(5);
    await expect(page.getByText("Still or again a cycle after cyc-0099 was resolved")).toBeVisible();
    await page.getByLabel("Agent proposal").selectOption("review");
    await expect(rows(page)).toHaveCount(1);
    await page.getByRole("button", { name: "Dismissed 1" }).click();
    await expect(rows(page)).toContainText("repo not read whole");
  });
});

test.describe("the ecosystem map", () => {
  const details = (page: Page) => page.getByRole("region", { name: "Details" });
  const node = (page: Page, id: string) => page.locator(`[data-node="${id}"]`);

  test("a node opens its details and the code behind each link; Back closes them", async ({ page }) => {
    await page.goto("/ui/topology");
    await expect(page.getByText("9 repos · 8 external services")).toBeVisible();
    await node(page, "forge").click();
    await expect(page).toHaveURL(/\?node=forge$/);
    await expect(details(page).getByRole("link", { name: "forge/file1.py:13" }).first()).toHaveAttribute("href", "https://github.com/example/forge/blob/0123abc/forge/file1.py#L13");
    await expect(details(page).getByRole("link", { name: "pack" })).toHaveAttribute("href", "/ui/packs/pack-forge-arch-2");
    await expect(node(page, "mill")).toHaveClass(/dim/);
    await details(page).getByRole("button", { name: "cortex" }).click();
    await expect(details(page).getByRole("heading", { name: "argus-cortex" })).toBeVisible();
    await page.goBack();
    await expect(details(page)).toContainText("How to read this");
  });

  test("works by keyboard: arrows move, Enter opens, Escape closes, and the list does the same", async ({ page }) => {
    await page.goto("/ui/topology");
    await node(page, "harbour").focus();
    await page.keyboard.press("ArrowRight");
    await expect(node(page, "lantern")).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(details(page).getByRole("heading", { name: "lantern" })).toBeVisible();
    await page.keyboard.press("Escape");
    await expect(details(page)).toContainText("How to read this");
    expect(await page.locator('.node[tabindex="0"]').count()).toBe(1);
    await page.getByRole("button", { name: "Qdrant" }).last().focus();
    await page.keyboard.press("Enter");
    await expect(details(page)).toBeFocused();
    await expect(details(page)).toContainText("Data stores · external service");
  });

  test("a kind switched off leaves the map and stays off after a reload", async ({ page }) => {
    await page.goto("/ui/topology");
    await expect(page.locator(".edge.uses")).toHaveCount(10);
    await page.getByRole("button", { name: "service use" }).click();
    await expect(page.locator(".edge.uses")).toHaveCount(0);
    await page.reload();
    await expect(page.locator(".edge.flow")).toHaveCount(5);
    await expect(page.locator(".edge.uses")).toHaveCount(0);
    await page.getByRole("button", { name: "service use" }).click();
    await expect(page).toHaveURL(/\/ui\/topology$/);
  });

  test("a link found in more files is drawn thicker, and the kinds are explained", async ({ page }) => {
    await page.goto("/ui/topology");
    await expect(page.locator(".edge.flow")).toHaveCount(5);
    const widths = await page.locator(".edge.imports").evaluateAll((els) => els.map((e) => parseFloat(getComputedStyle(e).strokeWidth)));
    expect(Math.max(...widths)).toBeGreaterThan(Math.min(...widths));
    expect(Math.max(...widths)).toBeLessThan(5);
    await expect(page.locator(".map-legend")).toContainText("thicker link: found in more files");
    await page.getByRole("button", { name: "About the kinds of link" }).focus();
    await expect(page.getByRole("tooltip").filter({ hasText: "pipeline diagram" })).toBeVisible();
  });

  test("the connections download says Kind as the list does, and names a broken rule's pack", async ({ page }) => {
    await page.goto("/ui/topology");
    await page.getByRole("button", { name: "All connections" }).click();
    const list = page.locator("section.card").filter({ has: page.getByRole("button", { name: "All connections" }) });
    const onPage = list.locator("tbody tr").filter({ hasText: "imports argus_cortex" }).first();
    await expect(onPage.getByRole("cell").nth(2)).toHaveText("imports argus_cortex");
    await list.getByRole("button", { name: "Download these connections" }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.getByRole("columnheader")).toHaveText([/^From/, /^To/, /^Kind/, /^Link type/, /^Pack/, /^Files/, /^Example/]);
    const row = dialog.getByRole("row").filter({ hasText: "imports argus_cortex" }).first();
    await expect(row.getByRole("cell").nth(2)).toHaveText("imports argus_cortex");
    await expect(row.getByRole("cell").nth(3)).toHaveText("code imports");
    await expect(dialog.getByRole("row").filter({ hasText: "call graph violation" }).getByRole("cell").nth(4)).toHaveText("pack-forge-arch-2");
  });

  test("a search lights its matches, shortens the list, and Enter opens the first", async ({ page }) => {
    await page.goto("/ui/topology");
    const search = page.getByRole("searchbox", { name: "Search repos and services" });
    await search.fill("workflow engine");
    await expect(page.getByText("1 match")).toBeVisible();
    await expect(node(page, "forge")).toHaveClass(/dim/);
    await expect(node(page, "looms")).not.toHaveClass(/dim/);
    await search.press("Enter");
    await expect(details(page).getByRole("heading", { name: "looms" })).toBeVisible();
  });

  test("typing in the middle of a search keeps the caret there", async ({ page }) => {
    await page.goto("/ui/topology");
    const search = page.getByRole("searchbox", { name: "Search repos and services" });
    await search.fill("loms");
    await expect(page).toHaveURL(/q=loms$/);
    await search.press("Home");
    await search.press("ArrowRight");
    await search.pressSequentially("ooo", { delay: 30 });
    await expect(search).toHaveValue("looooms");
    await expect(page).toHaveURL(/q=looooms$/);
  });

  test("an arrow with Alt on a node is the browser's", async ({ page }) => {
    await page.goto("/ui/topology");
    await node(page, "lantern").focus();
    await page.keyboard.press("Alt+ArrowRight");
    await expect(node(page, "lantern")).toBeFocused();
  });

  test("a link in the details keeps the keyboard there", async ({ page }) => {
    await page.goto("/ui/topology?node=forge");
    await details(page).getByRole("button", { name: "cortex" }).focus();
    await page.keyboard.press("Enter");
    await expect(details(page).getByRole("heading", { name: "argus-cortex" })).toBeVisible();
    await expect(details(page)).toBeFocused();
  });

  test("picking the open node from the list doesn't take the keyboard off the map later", async ({ page }) => {
    await page.goto("/ui/topology?node=forge");
    await page.getByRole("row").getByRole("button", { name: "forge", exact: true }).click();
    await expect(details(page)).toBeFocused();
    await node(page, "lantern").focus();
    await page.keyboard.press("Enter");
    await expect(details(page).getByRole("heading", { name: "lantern" })).toBeVisible();
    await expect(node(page, "lantern")).toBeFocused();
  });

  test("the mouse drags a node without opening it, pans the background, and zooms", async ({ page }) => {
    await page.goto("/ui/topology");
    const at = () => page.locator(".map > svg > g").getAttribute("transform");
    const spot = () => node(page, "mill").getAttribute("transform");
    await expect.poll(at).toContain("scale");
    const [view, before] = [await at(), await spot()];
    await node(page, "mill").locator("circle").first().scrollIntoViewIfNeeded(); // below the fold under the section's tabs
    const b = (await node(page, "mill").locator("circle").first().boundingBox())!;
    await page.mouse.move(b.x + b.width / 2, b.y + b.height / 2);
    await page.mouse.down();
    await page.mouse.move(b.x + 60, b.y + 40, { steps: 4 });
    await page.mouse.up();
    expect(await spot()).not.toBe(before);
    expect(await at()).toBe(view);
    await expect(details(page)).toContainText("How to read this");
    await page.evaluate(() => window.scrollTo(0, 0)); // the map's top corner back in view
    const map = (await page.locator(".map > svg").boundingBox())!;
    await page.mouse.move(map.x + 30, map.y + 30);
    await page.mouse.down();
    await page.mouse.move(map.x + 90, map.y + 60, { steps: 4 });
    await page.mouse.up();
    const panned = await at();
    expect(panned).not.toBe(view);
    await page.getByRole("button", { name: "Zoom in" }).click();
    await expect.poll(at).not.toBe(panned);
  });

  test("a mark that can't be loaded falls back to the ring, and the first scan says it is slow", async ({ page }) => {
    let answer = () => {};
    const held = new Promise<void>((done) => { answer = done; });
    await page.route("**/audit/topology/map.json", async (route) => { await held; await route.fallback(); });
    await page.goto("/ui/topology");
    await expect(page.getByText("Scanning the mirrors…")).toBeVisible();
    answer();
    await expect(node(page, "harbour").locator(".ring")).toHaveCount(1);
    await expect(node(page, "harbour").locator("image")).toHaveCount(0);
  });

  test("a GitHub address that isn't https is not a link", async ({ page, api }) => {
    api.answer("/audit/topology/map.json", { json: {
      nodes: [{ id: "forge", label: "forge", kind: "repo", group: "training", mark: false, area: "", role: "", service_role: null, violations: 0, files: 1,
        facets: [{ facet: "API", evidence: "a.py:1" }], badges: ["API"], wiki: false, github: "javascript:alert(1)", head: "x" }],
      edges: [], mentions: [], groups: { training: "Training" }, stage_colours: {}, counts: {}, topology_generated_at: null, min_files: 2,
    } });
    await page.goto("/ui/topology?node=forge");
    await expect(details(page).getByText("GitHub")).toBeVisible();
    await expect(details(page).getByRole("link", { name: /GitHub|a\.py/ })).toHaveCount(0);
  });
});

test("every page fits a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  for (const path of ["/ui/architecture", "/ui/architecture/extraction", "/ui/architecture/extraction?open=ext-0001", "/ui/architecture/cycles",
    "/ui/architecture/cycles/cyc-0001", "/ui/architecture/patterns", "/ui/topology?node=forge"]) {
    await page.goto(path);
    await expect(page.getByText("Loading…")).toHaveCount(0);
    await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
    await noSidewaysScroll(page);
  }
});

test("the wiki list counts what is stale, behind and dropped, and downloads", async ({ page }) => {
  await page.goto("/ui/wiki");
  const tile = (name: string) => page.locator(".kpi").filter({ hasText: name });
  await expect(tile("Repos with a wiki")).toContainText("3");
  await expect(tile("Behind dev")).toContainText("2");
  await expect(tile("Stale pages")).toContainText("3");
  await expect(tile("Claims dropped")).toContainText("508 citations checked");
  await page.getByRole("button", { name: "About claims dropped" }).first().focus();
  await expect(page.getByRole("tooltip").filter({ hasText: "citation check removed" }).first()).toBeVisible();
  await page.getByRole("button", { name: "View data" }).click();
  await expect(page.getByRole("dialog").getByRole("row")).toHaveCount(4);
});

// every page's styles stay loaded after a move inside the app, so the wiki's bars must not answer to another page's rules
test("the wiki list's bars keep their own styles after the Repos page was open", async ({ page }) => {
  await page.goto("/ui/repos");
  await expect(page.getByRole("heading", { level: 1 }).first()).toBeVisible();
  await page.getByRole("navigation", { name: "Main" }).locator('a[href="/ui/wiki"]').first().click();
  await expect(page).toHaveURL(/\/ui\/wiki$/);
  const zero = page.locator(".wiki-home tbody tr").filter({ hasText: "lantern" }).locator(".wiki-scaled");
  await expect(zero).toHaveCount(1);
  await expect(zero).toHaveText("0");
  expect(await zero.locator("i").evaluate((i) => i.getBoundingClientRect().width)).toBe(0);
  expect(await zero.evaluate((s) => getComputedStyle(s).marginTop)).toBe("0px");
});

test("a wiki whose commit can't be compared with dev is not counted as up to date", async ({ page, api }) => {
  type Home = { repos: { behind: boolean | null; commits: number | null; tip_sha: string | null }[] };
  const home = fixture<Home>("wiki/home.json");
  const unknown = { behind: null, commits: null, tip_sha: null };
  api.answer("/audit/wiki", { json: { ...home, repos: home.repos.map((r, i) => (i === 0 ? r : { ...r, ...unknown })) } });
  await page.goto("/ui/wiki");
  const tile = page.locator(".kpi").filter({ hasText: "Behind dev" });
  await expect(tile).toContainText("1");
  await expect(tile).toContainText("of 1 compared with dev · 2 not known");
  api.answer("/audit/wiki", { json: { ...home, repos: home.repos.map((r) => ({ ...r, ...unknown })) } });
  await page.reload();
  await expect(tile.locator(".value")).toHaveText("—");
  await expect(tile).toContainText("of 0 compared with dev · 3 not known");
});

test("the MCP page counts read-only and state-changing tools, and folds each tool's arguments", async ({ page }) => {
  await page.goto("/ui/mcp");
  await expect(page.getByRole("img", { name: "read-only 3, changes state: needs a token 2" })).toBeVisible();
  const tool = page.locator("#packs-list");
  await expect(tool.getByRole("table")).toBeHidden();
  await tool.getByText("2 arguments").click();
  await expect(tool.getByRole("cell", { name: "limit" })).toBeVisible();
});
