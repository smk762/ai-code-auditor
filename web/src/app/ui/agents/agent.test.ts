import { expect, test } from "vitest";
import { neutral } from "@/lib/palette";
import { agentToken, agentTokens } from "./agent";

test("agents drawn together each get their own colour, the first of a model keeping the model's", () => {
  const agents = ["cursor:grok-4.7", "fix-loop:grok-4.7", "antigravity:gemini-4-neon", "antigravity:gemini-4-carbon", "claude-code:claude-opus-5.5", "local:unknown-model"];
  const got = agentTokens(agents);
  expect(new Set(Object.values(got)).size).toBe(agents.length); // one model in two tools, two models of one family: never one colour
  expect(Object.values(got)).not.toContain(neutral());
  for (const first of ["cursor:grok-4.7", "antigravity:gemini-4-carbon", "claude-code:claude-opus-5.5"]) expect(got[first]).toBe(agentToken(first));
});

test("past the palette an agent is grey", () => {
  const got = agentTokens(Array.from({ length: 10 }, (_, i) => `tool:model-${i}`));
  expect(Object.values(got).filter((t) => t === neutral())).toHaveLength(2);
});
