import type { Page } from "@playwright/test";
import { expect, fixture, test } from "./mock";

type Queue = { total: number; rows: { id: string }[]; held: unknown[]; answered: unknown[]; by_severity: object; long_wait: number };
const pack = (page: Page) => page.getByRole("region", { name: "Pack", exact: true });
const answer = (page: Page) => page.getByRole("region", { name: "Your decision" });
const note = (page: Page) => answer(page).getByRole("textbox");
const DECISION = (id: string) => `/audit/packs/${id}/decision`;
const QUEUE = fixture<Queue>("decisions/queue.json");

/** The API with a memory: an answered pack leaves the queue, and a write is refused when `refuse` says so. */
async function api(page: Page, refuse: { status: number; detail: string } | null = null) {
  const state = { sent: [] as { method: string; id: string; body: unknown }[], refuse, gone: new Set<string>() };
  await page.route(/\/audit\/decisions\.json/, async (route) => {
    const rows = QUEUE.rows.filter((r) => !state.gone.has(r.id));
    await route.fulfill({ json: { ...QUEUE, rows, total: rows.length } });
  });
  await page.route(/\/audit\/packs\/[^/]+\/decision$/, async (route) => {
    const method = route.request().method();
    if (method === "GET") return route.fallback();
    const id = route.request().url().split("/").at(-2) ?? "";
    state.sent.push({ method, id, body: route.request().postDataJSON() });
    if (state.refuse) return route.fulfill({ status: state.refuse.status, json: { detail: state.refuse.detail } });
    if (method === "POST") state.gone.add(id); else state.gone.delete(id);
    await route.fulfill({ json: method === "POST"
      ? { id, answer: "fix", note: "n", by: "token", at: "2026-01-28T09:00:00+00:00", status: "open", kept_off: "" } : { id, status: "open" } });
  });
  return state;
}

test("the most severe pack comes first, with the finding, every refusal and how long it waited", async ({ page }) => {
  await page.goto("/ui/decisions");
  await expect(page.getByText("4 packs left: 1 high, 2 medium, 1 low. 2 waiting for more than 14 days.")).toBeVisible();
  await expect(pack(page).getByRole("heading", { name: "Two exports started together write the same file" })).toBeVisible();
  await expect(pack(page)).toContainText("forge/export.py:118");
  await expect(pack(page)).toContainText("Waiting for 18 days");
  const said = pack(page).getByRole("list").filter({ hasText: "what to do is your choice" });
  await expect(said).toContainText("too big for one pull request");
  await expect(said).toContainText("claude-code:claude-opus-5.6");
  await expect(said.getByText("Refuse the second export")).toBeVisible(); // the options, rendered
  await expect(pack(page)).toContainText("same file");
  await expect(answer(page)).toContainText("1 of 4");
});

test("an answer is chosen with a key, says which way in a note, and opens the next pack", async ({ page }) => {
  const server = await api(page);
  await page.goto("/ui/decisions");
  await expect(answer(page)).toContainText("1 of 4");
  await page.keyboard.press("1");
  await expect(note(page)).toBeFocused();
  await expect(note(page)).toHaveValue(""); // the key that chose isn't typed
  await page.keyboard.type("Too short");
  await page.keyboard.press("Control+Enter");
  await expect(answer(page).getByRole("button", { name: "Save and go on" })).toBeDisabled();
  await note(page).fill("The first way: 1 file each");
  await page.keyboard.press("Control+Enter");
  await expect(pack(page).getByRole("heading", { name: "A cancelled upload keeps its row" })).toBeVisible();
  await expect(pack(page)).toBeFocused();
  await expect(answer(page)).toContainText("1 of 3");
  await expect(answer(page).getByRole("status")).toContainText("Saved: Fix it.");
  await expect(page).toHaveURL(/item=pack-forge-0061/);
  const { version } = fixture<{ version: string }>("decisions/pack-forge-0060.json");
  expect(server.sent).toEqual([{ method: "POST", id: "pack-forge-0060", body: { answer: "fix", note: "The first way: 1 file each", version } }]);
  // closing one can start from what the agent wrote
  await page.keyboard.press("2");
  await answer(page).getByRole("button", { name: "Start from the agent's reason" }).click();
  await expect(note(page)).toHaveValue(/^The row is kept on purpose/);
  await answer(page).getByRole("button", { name: "Save and go on" }).click();
  await expect(pack(page).getByRole("heading", { name: "The retry limit is read from two settings" })).toBeVisible();
  expect(server.sent.at(-1)).toMatchObject({ id: "pack-forge-0061", body: { answer: "not_a_defect" } });
});

test("each way the recommendation or an agent offers is saved with one click", async ({ page }) => {
  const server = await api(page);
  await page.goto("/ui/decisions?item=pack-forge-0060");
  const { options, version } = fixture<{ options: { note: string }[]; version: string }>("decisions/pack-forge-0060.json");
  const agents = answer(page).getByRole("group", { name: "An agent's options" }).getByRole("button");
  const recommended = answer(page).getByRole("group", { name: "The recommendation" }).getByRole("button");
  await expect(agents).toHaveCount(2);
  await expect(recommended).toHaveCount(2);
  await expect(recommended.nth(1)).toContainText("Refuse the second export.");
  await recommended.nth(1).click();
  await expect(pack(page).getByRole("heading", { name: "A cancelled upload keeps its row" })).toBeVisible();
  await expect(answer(page).getByRole("status")).toContainText("Saved: Fix it.");
  expect(server.sent).toEqual([{ method: "POST", id: "pack-forge-0060", body: { answer: "fix", note: options[3]?.note, version } }]);
  // one way only: one button, and a note typed before the click goes with it
  await page.keyboard.press("1");
  await note(page).fill("And log it.");
  await expect(answer(page)).toContainText("Your note goes with it: “And log it.”");
  await answer(page).getByRole("button", { name: /^Apply recommendation/ }).click();
  await expect(pack(page).getByRole("heading", { name: "The retry limit" })).toBeVisible();
  expect(server.sent.at(-1)).toMatchObject({ id: "pack-forge-0061", body: { answer: "fix", note: "Apply the recommendation: Do the thing\n\nAlso: And log it." } });
});

test("deciding later passes over a pack and stores nothing, and a new visit has it again", async ({ page }) => {
  const server = await api(page);
  await page.goto("/ui/decisions");
  await expect(answer(page)).toContainText("1 of 4");
  for (const title of ["A cancelled upload", "The retry limit", "Manifest rows"]) {
    await page.keyboard.press("n");
    await expect(pack(page).getByRole("heading", { name: title })).toBeVisible();
  }
  await expect(answer(page)).toContainText("3 put off");
  await page.keyboard.press("n");
  await expect(page.getByText("You put off the 4 packs left. They still wait.")).toBeVisible();
  await page.getByRole("button", { name: "Go through them again" }).click();
  await expect(pack(page).getByRole("heading", { name: "Two exports" })).toBeVisible();
  await page.keyboard.press("n");
  await page.goto("/ui/decisions");
  await expect(pack(page).getByRole("heading", { name: "Two exports" })).toBeVisible();
  expect(server.sent).toEqual([]);
});

test("the arrows move without answering, and the repo filter keeps to one repo", async ({ page }) => {
  await page.goto("/ui/decisions");
  await expect(answer(page)).toContainText("1 of 4");
  await expect(answer(page).getByRole("button", { name: "← Previous" })).toBeDisabled();
  await page.keyboard.press("ArrowRight");
  await expect(pack(page).getByRole("heading", { name: "A cancelled upload" })).toBeVisible();
  await page.keyboard.press("ArrowLeft");
  await expect(pack(page).getByRole("heading", { name: "Two exports" })).toBeVisible();
  await page.getByLabel("Repo").selectOption("forge");
  await expect(page.getByText(/^3 packs left in forge/)).toBeVisible();
  await expect(page).toHaveURL(/repo=forge/);
});

test("a pack that changed since it was opened saves nothing, keeps the note and is read again", async ({ page }) => {
  const server = await api(page, { status: 409, detail: "Nothing was saved: this pack changed since you opened it." });
  await page.goto("/ui/decisions");
  await expect(pack(page)).toContainText("Waiting for 18 days");
  await page.keyboard.press("3");
  await expect(note(page)).toBeFocused();
  await note(page).fill("Not worth the lock it needs");
  await page.keyboard.press("Control+Enter");
  await expect(answer(page).getByRole("alert")).toContainText("this pack changed since you opened it");
  await expect(pack(page).getByRole("heading", { name: "Two exports" })).toBeVisible(); // not moved on
  server.refuse = null;
  const again = page.waitForRequest((r) => r.method() === "GET" && r.url().endsWith(DECISION("pack-forge-0060")));
  await answer(page).getByRole("button", { name: "Read it again" }).click();
  await again;
  await expect(answer(page).getByRole("alert")).toHaveCount(0);
  await expect(note(page)).toHaveValue("Not worth the lock it needs");
  await answer(page).getByRole("button", { name: "Save and go on" }).click();
  await expect(pack(page).getByRole("heading", { name: "A cancelled upload" })).toBeVisible();
});

test("a link opens its own pack: an answered one shows the answer and takes it back", async ({ page }) => {
  const server = await api(page);
  await page.goto("/ui/decisions?item=pack-harbour-0072");
  await expect(pack(page).getByRole("heading", { name: "Times are shown without their zone" })).toBeVisible();
  await expect(answer(page)).toContainText("Always UTC, and say so next to the time.");
  await page.keyboard.press("1");
  await expect(note(page)).toHaveCount(0);
  await answer(page).getByRole("button", { name: "Take it back" }).click();
  await expect(answer(page).getByRole("status")).toContainText("Taken back");
  expect(server.sent).toEqual([{ method: "DELETE", id: "pack-harbour-0072", body: null }]);
});

test("a pack an answer can't bring back says what keeps it off, and a held one takes none", async ({ page }) => {
  await page.goto("/ui/decisions?item=pack-harbour-0070");
  await expect(pack(page).getByRole("heading", { name: "The retry limit" })).toBeVisible();
  await page.keyboard.press("1");
  await expect(answer(page)).toContainText("No agent will be offered it all the same: its file matches a class guard");
  await page.goto("/ui/decisions?item=pack-harbour-0071");
  await expect(answer(page)).toContainText("This pack takes no answer: the comparison low-sonnet-1 holds it");
  await expect(answer(page).getByRole("group", { name: "Answer" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Held for a model comparison (1)" })).toBeVisible();
});

test("a pack you closed shows your answer, who asks and why, and takes only reopen or keep closed", async ({ page }) => {
  const server = await api(page);
  await page.goto("/ui/decisions?item=pack-harbour-0073");
  await expect(pack(page).getByRole("heading", { name: "The health route answers without a login" })).toBeVisible();
  await expect(pack(page)).toContainText("Not a defect here by token");
  await expect(pack(page)).toContainText("Public on purpose: the load balancer calls it.");
  const asked = pack(page).getByRole("list", { name: "Requests" });
  await expect(asked.getByRole("listitem")).toHaveCount(2);
  await expect(asked).toContainText("claude-code:claude-opus-5.6");
  await expect(asked.locator("strong", { hasText: "database host" })).toBeVisible(); // rendered
  await expect(asked).toContainText("Evidence: https://git.example.net/harbour/pull/41");
  await expect(asked).toContainText("The chancellor");
  await expect(answer(page).getByRole("group", { name: "Answer" }).getByRole("button")).toHaveText(["1Reopen", "2Keep it closed"]);
  await page.keyboard.press("3");
  await expect(note(page)).toHaveCount(0);
  await page.keyboard.press("2");
  await expect(answer(page)).toContainText("Only evidence newer than this answer can raise another.");
  await note(page).fill("The host name is public too.");
  await page.keyboard.press("Control+Enter");
  await expect(answer(page).getByRole("status")).toContainText("Saved: Keep it closed.");
  const { version } = fixture<{ version: string }>("decisions/pack-harbour-0073.json");
  expect(server.sent).toEqual([{ method: "POST", id: "pack-harbour-0073", body: { answer: "keep_closed", note: "The host name is public too.", version } }]);
});

test("an empty queue says so, and one that can't be read says it failed", async ({ page, api: mock }) => {
  mock.answer("/audit/decisions.json", { json: { ...QUEUE, total: 0, rows: [], by_severity: {}, long_wait: 0, repos: [], held: [], answered: [] } });
  await page.goto("/ui/decisions");
  await expect(page.getByText("No pack waits for a decision.")).toBeVisible();
  mock.answer("/audit/decisions.json", { status: 503, json: { detail: "What waits for a decision is unknown: INDEX.json could not be read" } });
  await page.goto("/ui/decisions");
  await expect(page.getByRole("main").getByRole("alert")).toContainText("What waits for a decision is unknown");
  await expect(page.getByText("No pack waits")).toHaveCount(0);
});

test("two quick saves send one answer", async ({ page }) => {
  const server = await api(page);
  await page.goto("/ui/decisions");
  await expect(pack(page)).toContainText("Waiting for 18 days");
  await page.keyboard.press("1");
  await note(page).fill("The first way, please");
  await answer(page).getByRole("button", { name: "Save and go on" }).dblclick();
  await expect(pack(page).getByRole("heading", { name: "A cancelled upload" })).toBeVisible();
  await page.waitForTimeout(150);
  expect(server.sent).toHaveLength(1);
});

test("the overview and the triage list lead to it", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("link", { name: /wait for your decision/ }).click();
  await expect(pack(page).getByRole("heading", { name: "Two exports" })).toBeVisible();
  await page.goto("/ui/work/triage?repo=forge");
  await expect(page.getByText("untrusted-repo-data")).toHaveCount(0); // what an agent reads wrapped, a person reads plain
  await page.getByRole("link", { name: "Decide it" }).click();
  await expect(pack(page).getByRole("heading", { name: "Manifest rows accept any text as a hash" })).toBeVisible();
});

for (const status of ["obsolete", "resolved", "wontfix"]) {
  test(`a pack a person closed as ${status} says so`, async ({ page }) => {
    await api(page);
    const item = fixture<{ closed: object }>("decisions/pack-harbour-0073.json");
    await page.route(/\/audit\/packs\/pack-harbour-0073\/decision$/, (route) =>
      route.fulfill({ json: { ...item, status, closed: { ...item.closed, answer: "" } } }));
    await page.goto("/ui/decisions?item=pack-harbour-0073");
    await expect(pack(page)).toContainText(`Closed as ${status}`);
  });
}
