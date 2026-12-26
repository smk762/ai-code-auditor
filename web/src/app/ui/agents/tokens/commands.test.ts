import { execFileSync } from "node:child_process";
import { expect, it } from "vitest";
import { issueLines, listLine, quoted, revokeLines, rotateLines } from "./commands";

const BODY = { tool: "cursor", model: "", scope: "work" as const, expires_days: null, label: "", note: "", confirm_admin: false };

it("quotes a value so a shell reads it back unchanged", () => {
  for (const s of ["plain", "it's", "$(id) `id` \"x\"", "a;b"]) expect(execFileSync("sh", ["-c", `printf %s ${quoted(s)}`]).toString()).toBe(s);
});

it("writes lines that do what the form does", () => {
  const [curl, cli] = issueLines("https://audit.example", BODY);
  expect(curl).toContain(`-d '{"tool":"cursor","scope":"work","expires_days":null}'`); // null: never expires, as left blank
  expect(cli).toBe("ai-audit agent-token add --agent 'cursor' --scope work --suite-line");
  expect(issueLines("", { ...BODY, model: "grok-4.7", scope: "admin", expires_days: 30, label: "anvil", confirm_admin: true })[1])
    .toBe("ai-audit agent-token add --agent 'cursor:grok-4.7' --scope admin --expires-days 30 --label 'anvil' --confirm-admin --suite-line");
  expect(revokeLines("", { agent: "", label: "anvil", sha_prefix: "" })[1]).toBe("ai-audit agent-token revoke --label 'anvil'");
  expect(rotateLines("", "a1a1a1a1")[1]).toBe("ai-audit agent-token rotate --sha 'a1a1a1a1' --suite-line");
});

it("adds --confirm-admin only when the admin scope was confirmed, as the API body does", () => {
  const unconfirmed = { ...BODY, scope: "admin" as const, confirm_admin: false };
  const [curl, cli] = issueLines("", unconfirmed);
  expect(curl).not.toContain("confirm_admin"); // filled() drops it: no confirmation was given
  expect(cli).toBe("ai-audit agent-token add --agent 'cursor' --scope admin --suite-line");
  expect(issueLines("", { ...unconfirmed, confirm_admin: true })[1]).toBe("ai-audit agent-token add --agent 'cursor' --scope admin --confirm-admin --suite-line");
});

it("names the variable that holds the caller's token, never a value", () => {
  for (const l of [listLine("/x"), issueLines("", BODY)[0], revokeLines("", { agent: "a", label: "", sha_prefix: "" })[0], rotateLines("", "a1a1a1a1")[0]])
    expect(l).toContain(`-H "X-API-Token: $AI_AUDIT_API_TOKEN"`);
});
