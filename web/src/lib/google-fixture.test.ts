import { expect, test } from "vitest";
import fixture from "../../fixtures/spend/google.json";

test("monitoring reads ok, with a note, when only the Gemini quotas are forbidden: as argus-tally records it", () => {
  const monitoring = fixture.sources.find((source) => source.id === "monitoring");

  expect(monitoring).toBeDefined();
  expect(monitoring?.status).toBe("ok");
  expect(monitoring?.detail).toContain("PermissionDenied: 403");
});
