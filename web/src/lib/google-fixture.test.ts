import { expect, test } from "vitest";
import fixture from "../../fixtures/spend/google.json";

test("monitoring source reports a failed read when Gemini quotas are forbidden", () => {
  const monitoring = fixture.sources.find((source) => source.id === "monitoring");

  expect(monitoring).toBeDefined();
  expect(monitoring?.status).toBe("error");
  expect(monitoring?.detail).toContain("PermissionDenied: 403");
});
