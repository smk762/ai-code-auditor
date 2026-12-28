import type { Page } from "@playwright/test";
import { expect, fixture, test } from "./mock";

const item = (page: Page) => page.getByRole("region", { name: /^Item/ });
const answer = (page: Page) => page.getByRole("region", { name: "Your label" });
const choice = (page: Page, name: string | RegExp) => answer(page).getByRole("button", { name });

/** Hold the answers to a write until told to let them go. */
async function hold(page: Page, path: string, json: unknown) {
  const sent: unknown[] = [];
  let free = () => {};
  const gate = new Promise<void>((r) => { free = r; });
  await page.route(`**${path}`, async (route) => {
    sent.push(route.request().postDataJSON());
    await gate;
    await route.fulfill({ json });
  });
  return { sent, free: () => free() };
}

test.describe("a queue", () => {
  test("a key saves the label, opens the next waiting item and puts the keyboard on it", async ({ page, api }) => {
    api.answer("/audit/outcome-labels", { json: { pack_id: "x", label: "no_repro", labelled: 2 } });
    await page.goto("/ui/outcome-labels");
    await expect(item(page)).toContainText("Retry loop never gives up");
    await expect(answer(page)).toContainText("1 of 5");
    await page.keyboard.press("8");
    await expect(item(page)).toContainText("Upload form keeps the old file name");
    await expect(item(page)).toBeFocused();
    await expect(answer(page)).toContainText("2 of 5");
    await expect(answer(page).getByRole("status")).toContainText("Saved: Tests ran but don't show the bug.");
    expect(api.sent).toEqual([{ pack_id: "pack-forge-0000000001", label: "no_repro" }]);
    await expect(page).toHaveURL(/item=pack-harbour-0000000002/);
    await answer(page).getByRole("button", { name: "Back to it" }).click();
    await expect(item(page)).toContainText("Retry loop never gives up");
    await expect(choice(page, /Tests ran/)).toHaveAttribute("aria-pressed", "true");
    await choice(page, /Tests ran/).click(); // the same pick again removes it
    await expect(answer(page).getByRole("status")).toContainText("Cleared.");
    expect(api.sent.at(-1)).toEqual({ pack_id: "pack-forge-0000000001", label: "" });
    await expect(item(page)).toContainText("Retry loop never gives up");
  });

  test("reads the ids and one item at a time, never the whole queue", async ({ page, api }) => {
    for (const path of ["/ui/repro-labels", "/ui/outcome-labels", "/ui/recurrence-labels", "/ui/harm-labels", "/ui/introduced-labels"]) {
      await page.goto(path);
      await expect(item(page).getByRole("heading").first()).toBeVisible();
    }
    const reads = api.calls.filter((c) => /labels\.json|harm-candidates/.test(c));
    expect(reads.length).toBeGreaterThan(9);
    expect(reads.filter((c) => !/[?&](index=true|id=)/.test(c))).toEqual([]);
  });

  test("two quick picks send one save", async ({ page }) => {
    const w = await hold(page, "/audit/outcome-labels", { pack_id: "x", label: "validator", labelled: 2 });
    await page.goto("/ui/outcome-labels");
    await expect(item(page)).toContainText("Retry loop");
    await page.keyboard.press("4");
    await page.keyboard.press("5");
    await choice(page, /Patch or base/).dispatchEvent("click");
    await expect(answer(page).getByRole("status")).toContainText("Saving…");
    w.free();
    await expect(item(page)).toContainText("Upload form");
    expect(w.sent).toEqual([{ pack_id: "pack-forge-0000000001", label: "validator" }]);
  });

  test("someone who moved on during a save stays where they went", async ({ page }) => {
    const w = await hold(page, "/audit/outcome-labels", { pack_id: "x", label: "validator", labelled: 2 });
    await page.goto("/ui/outcome-labels");
    await expect(item(page)).toContainText("Retry loop");
    await page.keyboard.press("4");
    await page.keyboard.press("ArrowRight");
    await page.keyboard.press("ArrowRight");
    await expect(item(page)).toContainText("Temporary folder");
    w.free();
    await expect(answer(page).getByRole("status")).toContainText("Saved:");
    await expect(item(page)).toContainText("Temporary folder");
  });

  test("a save that lands after the page was left doesn't touch the next page's address", async ({ page }) => {
    const w = await hold(page, "/audit/outcome-labels", { pack_id: "x", label: "validator", labelled: 2 });
    await page.goto("/ui/outcome-labels");
    await expect(item(page)).toContainText("Retry loop");
    await page.keyboard.press("4");
    await page.getByRole("navigation", { name: "Label queues" }).getByRole("link", { name: "Harm", exact: true }).click();
    await expect(item(page)).toContainText("a1b2c3d4e5f6");
    const landed = page.waitForResponse((r) => r.url().endsWith("/audit/outcome-labels"));
    w.free();
    await landed;
    await page.waitForTimeout(150);
    await expect(page).toHaveURL(/\/ui\/harm-labels$/);
    await expect(item(page)).toContainText("a1b2c3d4e5f6");
  });

  test("a double click labels one item", async ({ page, api }) => {
    api.answer("/audit/outcome-labels", { json: { pack_id: "x", label: "validator", labelled: 2 } });
    await page.goto("/ui/outcome-labels");
    await expect(item(page)).toContainText("Retry loop");
    await choice(page, /Validator gap/).dblclick({ delay: 60 });
    await expect(item(page)).toContainText("Upload form");
    await page.waitForTimeout(150);
    expect(api.sent).toHaveLength(1);
  });

  test("a held key labels nothing after the first item", async ({ page, api }) => {
    api.answer("/audit/outcome-labels", { json: { pack_id: "x", label: "validator", labelled: 2 } });
    await page.goto("/ui/outcome-labels");
    await expect(item(page)).toContainText("Retry loop");
    await page.keyboard.down("4");
    await expect(item(page)).toContainText("Upload form");
    await page.keyboard.down("4"); // a second down without an up is a repeat
    await page.keyboard.down("4");
    await page.keyboard.up("4");
    await page.waitForTimeout(150);
    expect(api.sent).toHaveLength(1);
  });

  test("no label before the evidence is on the page", async ({ page, api }) => {
    await page.route(/outcome-labels\.json\?id=/, (r) => r.fulfill({ status: 500, json: { detail: "mirror is busy" } }));
    await page.goto("/ui/outcome-labels");
    await expect(item(page).getByRole("alert")).toContainText("mirror is busy");
    await page.keyboard.press("1");
    await choice(page, /The fix is the test/).dispatchEvent("click");
    await page.waitForTimeout(100);
    expect(api.sent).toEqual([]);
    await page.unroute(/outcome-labels\.json\?id=/);
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(item(page)).toContainText("Retry loop");
  });

  test("a failed save keeps the choice and says it was not saved", async ({ page, api }) => {
    api.answer("/audit/repro-labels", { status: 503, json: { detail: "can't write the labels file: disk full" } });
    await page.goto("/ui/repro-labels");
    await expect(item(page)).toContainText("File handle kept open");
    await page.keyboard.press("2");
    await expect(answer(page).getByRole("alert")).toContainText("Not saved: Adjacent: right code, wrong property.");
    await expect(answer(page).getByRole("alert")).toContainText("disk full");
    await expect(choice(page, /Adjacent/)).toHaveClass(/unsaved/);
    await expect(choice(page, /Adjacent/)).toHaveAttribute("aria-pressed", "false");
    await expect(item(page)).toContainText("File handle kept open"); // not moved on
    await page.keyboard.press("ArrowRight");
    await answer(page).getByRole("button", { name: "open it" }).click();
    api.answer("/audit/repro-labels", { json: { pack_id: "x", label: "adjacent", labelled: 1 } });
    await choice(page, /Adjacent/).click();
    await expect(answer(page).getByRole("status")).toContainText("Saved: Adjacent");
    await expect(answer(page).getByRole("alert")).toHaveCount(0);
  });

  test("the list can pass over labelled items, and the address says so", async ({ page }) => {
    await page.goto("/ui/outcome-labels?item=pack-forge-0000000004");
    await page.getByLabel("Only items waiting for a label").click();
    await expect(page).toHaveURL(/show=waiting/);
    await expect(answer(page)).toContainText("5 of 5"); // the fourth has a label
    await page.keyboard.press("ArrowLeft");
    await expect(answer(page)).toContainText("3 of 5");
    await page.reload();
    await expect(item(page)).toContainText("Temporary folder");
    await expect(page.getByLabel("Only items waiting for a label")).toBeChecked();
  });

  test("a queue nobody has built says what to run, and a failed read says it failed", async ({ page, api }) => {
    api.answer("/audit/repro-labels.json", { status: 404, json: { detail: "No labelling queue yet" } });
    await page.goto("/ui/repro-labels");
    await expect(page.getByText("No labelling queue yet. Run ai-audit trust")).toBeVisible();
    await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
    api.answer("/audit/outcome-labels.json", { status: 500, json: { detail: "broken" } });
    await page.goto("/ui/outcome-labels");
    await expect(page.getByRole("main").getByRole("alert")).toContainText("broken");
  });
});

test.describe("notes", () => {
  const saved = { at: "2026-01-11T00:00:00+00:00", id: "x", label: "harmful", note: "broke the order", by: "token" };

  test("a typed note survives moving on, a failed save and a reload, and goes with the label", async ({ page, api }) => {
    api.answer("/audit/trust/harm-labels", { status: 503, json: { detail: "disk full" } });
    await page.goto("/ui/harm-labels");
    await expect(item(page)).toContainText("a1b2c3d4e5f6");
    const note = page.getByLabel("Note (optional)");
    await note.fill("broke the order 1"); // digits typed here are text, not a label
    expect(api.sent).toEqual([]);
    await note.press("Escape");
    await page.keyboard.press("ArrowRight");
    await expect(note).toHaveValue("");
    await page.keyboard.press("ArrowLeft");
    await expect(note).toHaveValue("broke the order 1");
    await choice(page, /Harmful/).click();
    await expect(answer(page).getByRole("alert")).toContainText("Not saved");
    await expect(note).toHaveValue("broke the order 1");
    await page.reload();
    await expect(note).toHaveValue("broke the order 1");
    api.answer("/audit/trust/harm-labels", { json: saved });
    await choice(page, /Harmful/).click();
    await expect(item(page)).toContainText("b2c3d4e5f607");
    expect(api.sent.at(-1)).toEqual({ id: "https://github.com/example/forge/pull/3@a1b2c3d4e5f60718", label: "harmful", note: "broke the order 1", fix: "" });
    await answer(page).getByRole("button", { name: "Back to it" }).click();
    await expect(note).toHaveValue("");
    await expect(answer(page)).toContainText("Labelled harmful by token");
    await expect(answer(page)).toContainText("broke the order");
  });

  test("the PR's commit is picked by mouse or arrow keys without leaving the item", async ({ page, api }) => {
    const body = fixture<{ items: { context: { commits: unknown[] } }[] }>("labelling/harm.json");
    const commits = ["a", "b"].map((s) => ({ sha: s.repeat(40), subject: `fix ${s}`, packs: ["pack-forge-0000000001"], shared: 1 }));
    body.items[0]!.context.commits = commits;
    await page.route(/harm-candidates\.json\?.*id=/, (r) => r.fulfill({ json: { ...body, items: [body.items[0]] } }));
    api.answer("/audit/trust/harm-labels", { json: saved });
    await page.goto("/ui/harm-labels");
    const radio = (name: RegExp) => item(page).getByRole("radio", { name });
    await item(page).getByText("fix a").click();
    await expect(radio(/fix a/)).toBeChecked();
    await expect(radio(/fix a/)).not.toBeFocused(); // the label keys work again
    await radio(/fix a/).focus();
    await page.keyboard.press("ArrowDown");
    await page.keyboard.press("ArrowLeft");
    await page.keyboard.press("ArrowRight");
    await expect(radio(/fix b/)).toBeChecked();
    await expect(radio(/fix b/)).toBeFocused();
    await choice(page, /Harmful/).click();
    await expect.poll(() => api.sent.length).toBe(1);
    expect(api.sent[0]).toMatchObject({ fix: "b".repeat(40) });
  });

  test("a label on an introduced finding reads the sample and its precision again", async ({ page, api }) => {
    api.answer("/audit/introduced-labels", { json: { ...saved, label: "real", repo: "forge", severity: "HIGH", pr: 3, side: "agent" } });
    await page.goto("/ui/introduced-labels?size=80");
    await expect(item(page)).toContainText("Draining through a set");
    const index = () => api.calls.filter((c) => c.includes("index=true")).length;
    const before = index();
    await page.keyboard.press("1");
    await expect(item(page)).toContainText("Chunk size read from the request");
    await expect.poll(index).toBeGreaterThan(before);
    expect(api.calls.filter((c) => c.includes("introduced-labels.json")).every((c) => c.includes("size=80"))).toBe(true);
    await expect(page.getByText("95% Wilson")).toBeHidden(); // no running score beside the question
    await page.getByRole("button", { name: "Precision so far", exact: true }).click();
    await expect(page.getByRole("img", { name: /^Precision of introduced findings with its 95% interval/ })).toBeVisible();
    await page.getByRole("button", { name: "View data" }).click();
    await expect(page.getByRole("dialog").getByRole("row", { name: /PR unknown/ })).toContainText("100%");
  });
});

test.describe("what a labeller must not see", () => {
  for (const round of ["recheck", "matched"]) {
    test(`recurrence ${round}: no pack link, status or pack id`, async ({ page }) => {
      await page.goto(`/ui/recurrence-labels?round=${round}`);
      await expect(item(page).getByRole("heading")).toHaveCount(2);
      await page.keyboard.press("ArrowRight");
      await expect(page).toHaveURL(/item=2$/);
      await expect(item(page).getByRole("link")).toHaveCount(0);
      await expect(item(page)).not.toContainText("in progress");
      expect(await page.getByRole("main").innerHTML()).not.toMatch(/pack-(forge|harbour|lantern)-/);
      await expect(page.getByText("the page doesn't say which")).toBeVisible();
    });
  }

  test("a blind round doesn't give a later finding's status away by its resolved date", async ({ page, api }) => {
    const body = fixture<{ items: { later: { status: string; resolved_at: string } }[] }>("labelling/recurrence-matched.json");
    body.items.forEach((i) => { i.later.status = "resolved"; i.later.resolved_at = "2025-12-20T10:00:00+00:00"; });
    await page.route(/recurrence-labels\.json\?.*id=/, (r) => r.fulfill({ json: body }));
    await page.goto("/ui/recurrence-labels?round=matched");
    await expect(page.getByRole("region", { name: "Resolved finding" })).toContainText("resolved 2025-12-05");
    await expect(page.getByRole("region", { name: "Later finding" })).toContainText("found ");
    await expect(page.getByRole("region", { name: "Later finding" })).not.toContainText("resolved");
    expect(api.sent).toEqual([]);
  });

  test("recurrence round 1 does link its packs", async ({ page }) => {
    await page.goto("/ui/recurrence-labels");
    await expect(item(page).getByRole("link", { name: "open pack" })).toHaveCount(2);
    await expect(item(page)).toContainText("in progress");
  });

  test("the gold set shows text and path only, and its address names no repo", async ({ page, api }) => {
    api.answer("/audit/class-gold", { json: { id: "x", label: "unclear", labelled: 2, total: 4 } });
    await page.goto("/ui/class-gold");
    await expect(item(page)).toContainText("Failed delivery");
    for (const k of ["1", "2", "0"]) await page.keyboard.press(k); // no digit favours the first classes
    expect(api.sent).toEqual([]);
    await page.keyboard.press("u");
    await expect(item(page)).toContainText("Total counts cancelled orders");
    await expect(page).toHaveURL(/item=3$/);
    expect(api.sent).toEqual([{ id: "pack-forge-0000000062", label: "unclear" }]);
    expect(await page.getByRole("main").innerHTML()).not.toContain("pack-");
  });

  test("a settle round says neither the first label nor which were missed, and a pick can't be cleared", async ({ page, api }) => {
    const body = fixture<{ items: { id: string; first?: string }[] }>("labelling/class-gold-settle.json");
    body.items.forEach((i) => { i.first = "race_condition"; }); // even if the API sent it
    api.answer("/audit/class-gold.json", { json: body });
    api.answer("/audit/class-gold/settle", { json: { id: "x", label: "test_quality", labelled: 1, total: 2 } });
    await page.goto("/ui/class-gold?settle=1");
    await expect(page.getByRole("heading", { name: "Pick the class again" })).toBeVisible();
    await expect(page.getByText("you aren't told which, or what you picked before")).toBeVisible();
    await expect(page.getByText("first label")).toHaveCount(0);
    await expect(page.locator(".choice.before")).toHaveCount(0);
    await choice(page, "test_quality").click();
    await answer(page).getByRole("button", { name: "Back to it" }).click();
    await choice(page, "test_quality").click();
    await expect.poll(() => api.sent.length).toBe(2);
    expect(api.sent.map((s) => (s as { label: string }).label)).toEqual(["test_quality", "test_quality"]);
  });

  test("a re-check shows the first label and its definition, and saves to its own route", async ({ page, api }) => {
    api.answer("/audit/class-gold/recheck", { json: { id: "x", label: "silent_failure", labelled: 1, total: 2 } });
    await page.goto("/ui/class-gold?recheck=1");
    await expect(item(page)).toContainText("Your first label: silent_failure (dashed). Its definition: An error is swallowed");
    await expect(choice(page, "silent_failure")).toHaveClass(/before/);
    await choice(page, "silent_failure").click();
    await expect(item(page)).toContainText("Total counts cancelled orders");
    expect(api.calls).toContain("POST /audit/class-gold/recheck");
  });
});

test.describe("class relabel", () => {
  /** Keep/move tests drive a still-waiting first row. The fixture's saved relabel is the v9 decision. */
  function withFirstWaiting() {
    const body = fixture<{ items: { relabel: string }[] }>("labelling/class-relabel.json");
    const first = body.items[0];
    if (first) first.relabel = "";
    return body;
  }

  test("keeps the current label with 1, and never shows the superseded one", async ({ page, api }) => {
    api.answer("/audit/class-relabel.json", { json: withFirstWaiting() });
    api.answer("/audit/class-relabel", { json: { id: "x", relabel: "unhandled_error" } });
    await page.goto("/ui/class-relabel");
    await expect(choice(page, "Keep unhandled_error")).toBeVisible();
    await expect(item(page)).not.toContainText("missing_validation");
    await page.keyboard.press("1");
    await expect(answer(page).getByRole("status")).toContainText("Every item has a label.");
    expect(api.sent).toEqual([{ id: "pack-harbour-0000000081", label: "unhandled_error" }]);
  });

  test("stepping through the other classes saves nothing until one is used", async ({ page, api }) => {
    api.answer("/audit/class-relabel.json", { json: withFirstWaiting() });
    api.answer("/audit/class-relabel", { json: { id: "x", relabel: "resource_leak" } });
    await page.goto("/ui/class-relabel");
    await page.getByLabel("Another class").selectOption("race_condition");
    await page.getByLabel("Another class").selectOption("resource_leak");
    await expect(answer(page)).toContainText("opened and not released on every path");
    expect(api.sent).toEqual([]);
    await answer(page).getByRole("button", { name: "Use it" }).click();
    await expect.poll(() => api.sent).toEqual([{ id: "pack-harbour-0000000081", label: "resource_leak" }]);
    await expect(page.getByText("3 of 3 done (2 moved)")).toBeVisible();
  });

  test("a double click on the last waiting row's other class doesn't take the label off again", async ({ page, api }) => {
    const body = fixture<{ items: { id: string; label: string; relabel: string }[] }>("labelling/class-relabel.json");
    body.items.forEach((i, k) => { i.relabel = k ? i.label : ""; });
    api.answer("/audit/class-relabel.json", { json: body });
    api.answer("/audit/class-relabel", { json: { id: "x", relabel: "resource_leak" } });
    await page.goto("/ui/class-relabel");
    await page.getByLabel("Another class").selectOption("resource_leak");
    await answer(page).getByRole("button", { name: "Use it" }).dblclick({ delay: 60 });
    await page.waitForTimeout(150);
    expect(api.sent).toEqual([{ id: body.items[0]?.id, label: "resource_leak" }]);
    await expect(answer(page).getByRole("status")).toContainText("Every item has a label.");
  });

  test("no round is an empty state, not an error", async ({ page, api }) => {
    api.answer("/audit/class-relabel.json", { status: 404, json: { detail: "No relabel round for v9, or no gold set." } });
    await page.goto("/ui/class-relabel");
    await expect(page.getByText("Nothing to relabel")).toBeVisible();
    await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
  });
});

test("a desk shows how far the labels are toward what is needed, and explains its words", async ({ page }) => {
  await page.goto("/ui/outcome-labels");
  await expect(page.locator("header.page").getByRole("img", { name: "1 of the 50 labels needed" })).toBeVisible();
  await page.getByRole("button", { name: "About outcome cause" }).focus();
  await expect(page.getByRole("tooltip").filter({ hasText: "pack ended unverified" })).toBeVisible();
});

test("harm: waiting ones first, labelled ones on request, and a PR link only when it is https", async ({ page }) => {
  await page.goto("/ui/harm-labels");
  await expect(item(page).getByRole("link", { name: "PR #3" })).toHaveAttribute("href", "https://github.com/example/forge/pull/3");
  await expect(item(page).getByRole("link", { name: "a1b2c3d4e5f6" })).toHaveAttribute("href", "https://github.com/example/forge/commit/a1b2c3d4e5f60718");
  await expect(item(page)).toContainText("3 models have answered. What they said shows here once you have labelled it");
  await expect(item(page)).not.toContainText("The council said");
  // what the label turns on: the PR's own change, why the commit was matched, and what came back
  await expect(item(page)).toContainText("queue: drain each job once");
  await expect(item(page).getByLabel("Where the commit names the PR")).toContainText("after #3");
  await expect(item(page)).toContainText("Came back (regressed) as pack-forge-0002, which the later commit works.");
  await expect(item(page)).toContainText("1 of the PR's 2 and the later commit's 1");
  await expect(item(page).getByLabel("PR diff")).toContainText("for job in set(queue)");
  await page.keyboard.press("ArrowRight");
  await expect(item(page)).toContainText("PR #5");
  await expect(item(page)).toContainText("can't move a rank");
  await expect(item(page).getByRole("link")).toHaveCount(0);
  await expect(item(page)).toContainText("Not known: the repo's mirror doesn't have both changes.");
  await expect(answer(page).getByRole("button", { name: "Next →" })).toBeDisabled();
  await page.getByLabel("Only items waiting for a label").click();
  await expect(page).toHaveURL(/show=all/);
  await expect(page.getByLabel("Only items waiting for a label")).not.toBeChecked();
  await page.keyboard.press("ArrowRight");
  await expect(answer(page)).toContainText("Labelled false match by a person");
  // the council shows only on an item a person has labelled, with whether it matched the first label
  await expect(item(page)).toContainText("The council said incomplete: your first label did not.");
  await expect(item(page)).toContainText("example-model-c false match (90% sure) Only the help text changes.");
});

test("a skipped item is not counted as still needing a label", async ({ page, api }) => {
  const queue = { id: "outcome", total: 80, answered: 30, counted: 24, needed: 80, generated_at: null, missing: "" };
  api.answer("/audit/labelling.json", { json: { queues: [queue] } });
  await page.goto("/ui/labelling");
  const tile = (name: string) => page.locator(".kpi").filter({ hasText: name });
  await expect(tile("Labels still needed").locator(".value, strong, b").first()).toHaveText("50"); // 80 − 30 with a label; the 6 skips wait for nobody
  await expect(tile("Labels given")).toContainText("6 of them skips");
});

test("the queues page puts what waits first and links every round", async ({ page }) => {
  await page.goto("/ui/labelling");
  const card = (name: string) => page.locator("section.card").filter({ has: page.getByRole("heading", { name }) });
  await expect(card("Waiting for labels").getByRole("listitem")).toHaveCount(5);
  await expect(card("Waiting for labels")).toContainText("10 of 50 needed");
  await expect(card("Done, or not started")).toContainText("No matched round yet: run ai-audit embeddings matched.");
  const tile = (name: string) => page.locator(".kpi").filter({ hasText: name });
  await expect(tile("Queues waiting")).toContainText("5");
  await expect(tile("Labels still needed")).toContainText("121"); // 40 + 2 + 18 + 50 + 11
  await expect(card("Waiting for labels").getByRole("img", { name: "10 counted, 2 skipped, 108 without a label, of 120; 50 needed" })).toBeVisible();
  await page.getByRole("button", { name: "About outcomes" }).focus();
  await expect(page.getByRole("tooltip").filter({ hasText: "Measures the rules that name the cause." })).toBeVisible();
  await page.getByRole("link", { name: "Recurrence: blind recheck" }).click();
  await expect(page.getByRole("heading", { name: "Recheck: the same defect, or not?" })).toBeVisible();
});

test("class review lists the four kinds of evidence", async ({ page, api }) => {
  await page.goto("/ui/class-review");
  for (const h of ["Suggestions (1)", "New class candidates (2)", "Split candidates (1)", "Boundary candidates (1)"]) {
    await expect(page.getByRole("button", { name: h, exact: true })).toBeVisible();
  }
  const tile = (name: string) => page.locator(".kpi").filter({ hasText: name });
  await expect(tile("Vote precision")).toContainText("90%");
  await expect(tile("Vote precision")).toContainText("9 right of 10 predictions");
  await expect(tile("Vote coverage")).toContainText("10 of 40 classed packs");
  await expect(page.locator(".kpi").first()).toContainText("40 classed (33%) · 80 unclassed");
  const overlap = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Classes that overlap" }) });
  await overlap.getByRole("button", { name: "View data" }).click();
  await expect(page).toHaveURL(/data=boundary/);
  await expect(page.getByRole("dialog").getByRole("row")).toHaveCount(2);
  await page.keyboard.press("Escape");
  await expect(page.getByRole("img", { name: "missing_timeout 2" })).toBeVisible();
  await page.getByRole("button", { name: "About vote precision" }).focus();
  await expect(page.getByRole("tooltip").filter({ hasText: "how far to trust a suggestion" })).toBeVisible();
  await expect(page.getByRole("link", { name: "Registry call waits for ever" })).toHaveAttribute("href", "/ui/packs/pack-forge-00000000a1");
  api.answer("/audit/class-review.json", { status: 404, json: { detail: "none" } });
  await page.reload();
  await expect(page.getByText("No report yet.")).toBeVisible();
});

test("class review: a pack close to no other of its class is not counted as one of the class's groups", async ({ page, api }) => {
  // the report puts every pack of a class in one group, so a pack alone is a group of one (auditor/class_review.py)
  type Group = { size: number; packs: object[] };
  type Report = { split: { finding_class: string; packs: number; groups: Group[] }[] };
  const report = fixture<Report>("labelling/class-review.json");
  const [first, second, pair] = report.split[0]?.groups ?? [];
  const alone = (pair?.packs ?? []).map((p) => ({ size: 1, packs: [p] }));
  api.answer("/audit/class-review.json", { json: { ...report, split: [{ ...report.split[0], groups: [first, second, ...alone] }] } });
  await page.goto("/ui/class-review");
  const apart = page.locator("section.card").filter({ has: page.getByRole("heading", { name: "Classes that fall apart" }) });
  await apart.getByRole("button", { name: "View data" }).click();
  const row = page.getByRole("dialog").getByRole("row").nth(1);
  await expect(page.getByRole("dialog").getByRole("columnheader")).toHaveText([/^Class/, /^Packs/, /^Groups/, /^Group sizes/, /^On their own/]);
  await expect(row.getByRole("cell")).toHaveText(["resource_leak", "9", "2", "4 + 3", "2"]);
});

test("every labelling page fits a phone", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 800 });
  for (const path of ["labelling", "outcome-labels", "harm-labels", "introduced-labels", "recurrence-labels", "repro-labels", "class-review", "class-relabel", "class-gold"]) {
    await page.goto(`/ui/${path}`);
    await expect(page.getByRole("main").locator(".card").nth(1)).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), path).toBeLessThanOrEqual(0);
  }
});
