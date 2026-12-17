import type { Page } from "@playwright/test";
import { expect, type Mock, test } from "./mock";

// Invented: no token looks like these two.
const NEW = "aat_invented-new-token-value";
const PERSON = "invented-person-token";
const ISSUED = {
  token: NEW, sha256: "0a0a0a0a0a0a", agent: "claude-code:claude-opus-5.5", scope: "work", label: "anvil", suite_var: "AUDIT_WORK_OPUS",
  suite_line: `AUDIT_WORK_OPUS=${NEW}`, suite_file: "/etc/example/suite.env", shown_once: "This is the only time the token is shown.",
};
const line = (page: Page) => page.getByLabel("Suite file line with the new token");
const list = (page: Page) => page.locator("table").first().locator("tbody tr");
const issueForm = (page: Page) => page.getByRole("form", { name: "Issue a token" });

async function issue(page: Page, api: Mock) {
  api.answer("/audit/agents/tokens", { json: ISSUED });
  await page.goto("/ui/agents/tokens");
  await expect(list(page)).toHaveCount(4);
  await issueForm(page).getByLabel("Model").fill("claude-opus-5.5");
  await issueForm(page).getByLabel("Machine label").fill("anvil");
  await issueForm(page).getByRole("button", { name: "Issue" }).click();
  await expect(line(page)).toHaveValue(ISSUED.suite_line);
}

/** Everywhere a browser could keep it. */
const kept = (page: Page) => page.evaluate(async () => JSON.stringify([
  { ...localStorage }, { ...sessionStorage }, document.cookie, location.href, history.state,
  (await indexedDB.databases()).map((d) => d.name), await caches.keys(),
]));

test("a new token is shown once: never stored, logged or put in the address, and gone once closed", async ({ page, api }) => {
  const logged: string[] = [];
  page.on("console", (m) => logged.push(m.text()));
  await issue(page, api);
  expect(api.sent).toEqual([{ tool: "claude-code", model: "claude-opus-5.5", scope: "work", expires_days: 90, label: "anvil", note: "", confirm_admin: false }]);
  await expect(line(page)).toHaveAttribute("autocomplete", "off");
  await expect(page.getByRole("region", { name: "New token" })).toContainText("/etc/example/suite.env on anvil");
  expect(await kept(page)).not.toContain(NEW);
  await page.getByRole("region", { name: "New token" }).getByRole("button", { name: "Close" }).click();
  await expect(line(page)).toHaveCount(0);
  expect(await page.content()).not.toContain(NEW);
  expect(await kept(page)).not.toContain(NEW);
  expect(logged.join("\n")).not.toContain(NEW);
  expect(api.calls.join("\n")).not.toContain(NEW);
});

test("leaving the page drops a new token: coming back doesn't show it", async ({ page, api }) => {
  await issue(page, api);
  await page.getByRole("link", { name: "activity per agent" }).click();
  await expect(page.getByRole("heading", { name: "Agent activity" })).toBeVisible();
  await page.goBack();
  await expect(list(page)).toHaveCount(4);
  await expect(line(page)).toHaveCount(0);
  expect(await page.content()).not.toContain(NEW);
});

test("a page kept for the Back button holds no token", async ({ page, api }) => {
  await issue(page, api);
  await page.evaluate(() => window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true })));
  await expect(line(page)).toHaveCount(0);
});

test("while a new token is on screen another can't replace it, but a revoke still goes", async ({ page, api }) => {
  await issue(page, api);
  await expect(issueForm(page).getByRole("button", { name: "Issue" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Rotate a1a1a1a1a1a1" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Revoke a1a1a1a1a1a1" })).toBeEnabled();
});

test("the list asks for a credential, sends it as a header and keeps it for the tab only", async ({ page }) => {
  const headers: (string | undefined)[] = [];
  await page.route(/tokens\.json/, async (route) => {
    const given = route.request().headers()["x-api-token"];
    headers.push(given);
    if (given === PERSON) await route.fallback();
    else await route.fulfill({ status: 401, contentType: "application/json", body: JSON.stringify({ detail: "no credentials" }) });
  });
  await page.goto("/ui/agents/tokens");
  await page.getByLabel("API token or auth code").fill(PERSON);
  await page.getByRole("button", { name: "Continue" }).click();
  await expect(list(page)).toHaveCount(4);
  expect(headers).toEqual([undefined, PERSON]);
  expect(page.url()).not.toContain(PERSON);
  expect(await page.evaluate(() => JSON.stringify({ ...localStorage }))).not.toContain(PERSON);
});

test("with no credential nothing is listed, and Load asks again", async ({ page, api }) => {
  api.answer("/audit/agents/tokens.json", { status: 401, json: { detail: "no credentials" } });
  await page.goto("/ui/agents/tokens");
  await page.getByRole("button", { name: "Cancel" }).click();
  await expect(page.getByRole("alert").filter({ hasText: "no token given" })).toBeVisible();
  await page.getByRole("button", { name: "Load" }).click();
  await expect(page.getByRole("dialog")).toBeVisible();
});

test("revoking asks first, and cancelling sends nothing", async ({ page, api }) => {
  api.answer("/audit/agents/tokens/revoke", { json: { revoked: ["a1a1a1a1a1a1"], count: 1 } });
  await page.goto("/ui/agents/tokens");
  await page.getByRole("button", { name: "Revoke a1a1a1a1a1a1" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();
  expect(api.sent).toEqual([]);
  await page.getByRole("button", { name: "Revoke a1a1a1a1a1a1" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Revoke" }).click();
  await expect(page.getByText("Revoked 1 token: a1a1a1a1a1a1.")).toBeVisible();
  expect(api.sent).toEqual([{ sha_prefix: "a1a1a1a1a1a1", agent: "", label: "" }]);
  await expect.poll(() => api.calls.filter((c) => c.startsWith("GET /audit/agents/tokens.json")).length).toBe(2); // read again
});

test("rotating asks first, then shows the replacement once", async ({ page, api }) => {
  api.answer("/audit/agents/tokens/a1a1a1a1a1a1/rotate", { json: { ...ISSUED, expires: null, old_sha256: "a1a1a1a1a1a1", old_revoked_at: "2026-12-17T09:00:00+00:00" } });
  await page.goto("/ui/agents/tokens");
  await page.getByRole("button", { name: "Rotate a1a1a1a1a1a1" }).click();
  await expect(page.getByRole("dialog")).toContainText("keeps working for 24 h");
  expect(api.sent).toEqual([]);
  await page.getByRole("dialog").getByRole("button", { name: "Rotate" }).click();
  await expect(line(page)).toHaveValue(ISSUED.suite_line);
  await expect(page.getByRole("region", { name: "New token" })).toContainText("a1a1a1a1a1a1 stops 17 Dec 2026");
  expect(await kept(page)).not.toContain(NEW);
});

test("a token already being replaced can only be revoked", async ({ page }) => {
  await page.goto("/ui/agents/tokens");
  await expect(page.getByRole("button", { name: "Revoke b2b2b2b2b2b2" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Rotate b2b2b2b2b2b2" })).toHaveCount(0);
});

test("revoking many needs an agent or a machine, and asks first", async ({ page, api }) => {
  api.answer("/audit/agents/tokens/revoke", { json: { revoked: [], count: 0 } });
  await page.goto("/ui/agents/tokens");
  const form = page.getByRole("form", { name: "Revoke many" });
  await form.getByRole("button", { name: "Revoke" }).click();
  await expect(page.getByText("Name an agent or a machine label.")).toBeVisible();
  await form.getByLabel("Machine label").fill("anvil");
  await form.getByRole("button", { name: "Revoke" }).click();
  await expect(page.getByRole("dialog")).toContainText("Every live token on anvil");
  expect(api.sent).toEqual([]);
  await page.getByRole("dialog").getByRole("button", { name: "Revoke" }).click();
  await expect(page.getByText("Revoked 0 tokens.")).toBeVisible();
  expect(api.sent).toEqual([{ agent: "", label: "anvil", sha_prefix: "" }]);
});

test("an admin token needs its own tick, and a refusal is shown with nothing issued", async ({ page, api }) => {
  api.answer("/audit/agents/tokens", { status: 422, json: { detail: "an admin token can decide and override" } });
  await page.goto("/ui/agents/tokens");
  await expect(page.getByLabel(/I mean to issue an admin token/)).toHaveCount(0);
  await issueForm(page).getByLabel("Scope").selectOption("admin");
  await expect(page.getByLabel(/I mean to issue an admin token/)).not.toBeChecked();
  await issueForm(page).getByRole("button", { name: "Issue" }).click();
  await expect(page.getByText(/Not issued: 422 an admin token can decide/)).toBeVisible();
  expect(api.sent).toEqual([expect.objectContaining({ scope: "admin", confirm_admin: false })]);
  await expect(line(page)).toHaveCount(0);
});

test("two quick clicks issue one token", async ({ page, api }) => {
  api.answer("/audit/agents/tokens", { json: ISSUED });
  await page.goto("/ui/agents/tokens");
  await expect(list(page)).toHaveCount(4);
  await issueForm(page).getByRole("button", { name: "Issue" }).evaluate((b: HTMLButtonElement) => { b.click(); b.click(); });
  await expect(line(page)).toBeVisible();
  expect(api.sent.length).toBe(1);
});

test("filters go to the server, and dead tokens show when asked", async ({ page }) => {
  await page.goto("/ui/agents/tokens");
  await page.getByLabel("show revoked and expired").click();
  await expect(list(page)).toHaveCount(6);
  await page.getByRole("group", { name: "Filters" }).getByLabel("Scope").selectOption("read");
  await expect(list(page)).toHaveCount(1);
  await expect(page).toHaveURL(/scope=read/);
});

test("activity switches between the month and 7 days, and its spend is on By agent", async ({ page }) => {
  await page.goto("/ui/agents");
  const usage = page.locator("table.usage tbody tr");
  await expect(usage.first()).toContainText("360");
  await expect(page.locator("table.usage thead")).not.toContainText("Spend");
  await expect(usage.first()).not.toContainText("$");
  await page.getByRole("button", { name: "Last 7 days" }).click();
  await expect(page).toHaveURL(/window=7d/);
  await expect(usage.first()).toContainText("120");
  await expect(usage.filter({ hasText: "on anvil" }).first()).toContainText("—"); // PRs aren't split by machine
  await usage.first().getByRole("link").click();
  await expect(page).toHaveURL(/\/ui\/agents\/tokens\?agent=claude-code%3Aclaude-opus-5.5$/);
});

test("usage says so when none is stored yet", async ({ page, api }) => {
  api.answer("/audit/agents/usage.json", { status: 404, json: { detail: "No stored agent usage yet" } });
  await page.goto("/ui/agents");
  await expect(page.getByRole("alert").filter({ hasText: "No stored agent usage yet" })).toBeVisible();
});

test("the write requests show without the list's credential, and say so when they can't be read again", async ({ page, api }) => {
  api.answer("/audit/agents/tokens.json", { status: 401, json: { detail: "no credentials" } });
  await page.goto("/ui/agents/tokens");
  const writes = page.locator("main section.card").filter({ has: page.getByRole("heading", { name: "Write requests", exact: true }) });
  await expect(writes.locator("table tbody tr").first()).toBeVisible();
  await expect(writes).toContainText("write requests in");
  await page.getByRole("dialog").getByRole("button", { name: "Cancel" }).click();
  await page.getByRole("navigation", { name: "Main" }).locator('a[href="/ui/runs"]').first().click();
  await expect(page).toHaveURL(/\/ui\/runs$/);
  api.answer("/audit/actions.json", { status: 500, json: { detail: "bad file" } });
  await page.goBack();
  await expect(writes.getByText("Could not refresh: 500 bad file")).toBeVisible();
});
