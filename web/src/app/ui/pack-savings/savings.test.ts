import { expect, test } from "vitest";
import { by, tok } from "./savings";

test("a repo with no saving sorts below every other", () => {
  const repo = (name: string, saving: number | null) => ({ repo: name, saving_vs_targeted: saving }) as Parameters<ReturnType<typeof by>>[0];
  const rows = [repo("none", null), repo("zero", 0), repo("most", .8)];
  expect([...rows].sort(by("saving_vs_targeted", false)).map((r) => r.repo)).toEqual(["most", "zero", "none"]);
  expect([...rows].sort(by("repo", true)).map((r) => r.repo)).toEqual(["most", "none", "zero"]);
});

test("a count just under a million rounds up to 1.00M, not 1000k", () => {
  expect(tok(999_499)).toBe("999k");
  expect(tok(999_500)).toBe("1.00M");
  expect(tok(999_999)).toBe("1.00M");
  expect(tok(1_000_000)).toBe("1.00M");
  expect(tok(1_250_000)).toBe("1.25M");
  expect(tok(42_000)).toBe("42k");
});

test("a missing string sorts below every real value, not as the word null", () => {
  const row = (repo: string | null | undefined) => ({ repo }) as Parameters<ReturnType<typeof by>>[0];
  expect([row("zebra"), row(null), row("alpha")].sort(by("repo", true)).map((r) => r.repo)).toEqual(["alpha", "zebra", null]);
  expect([row("zebra"), row(undefined), row("alpha")].sort(by("repo", true)).map((r) => r.repo)).toEqual(["alpha", "zebra", undefined]);
  expect([row("zebra"), row(null), row("alpha")].sort(by("repo", false)).map((r) => r.repo)).toEqual(["zebra", "alpha", null]);
});

test("a missing number sorts last in both directions", () => {
  const row = (repo: string, n: number | null) => ({ repo, bundle_tokens: n }) as Parameters<ReturnType<typeof by>>[0];
  const rows = [row("none", null), row("a", 1), row("b", 5)];
  expect([...rows].sort(by("bundle_tokens", true)).map((r) => r.repo)).toEqual(["a", "b", "none"]);
  expect([...rows].sort(by("bundle_tokens", false)).map((r) => r.repo)).toEqual(["b", "a", "none"]);
});
