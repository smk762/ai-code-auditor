import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";

// The address bar is the way in: /ui/prs/fixes?outcome= is what useUrlState hands the page.
const url = vi.hoisted(() => ({ outcome: "" }));
const sent = vi.hoisted(() => ({ outcome: undefined as string | undefined }));

vi.mock("@/lib/location", () => ({
  useUrlState: () => ({
    state: { days: "30", agent: "", outcome: url.outcome, offset: "0" },
    set: () => {},
    push: () => {},
  }),
}));

vi.mock("@/lib/api", () => ({
  useApi: (_path: string, params?: { query?: { outcome?: string } }) => {
    sent.outcome = params?.query?.outcome;
    return { data: undefined, error: "", loading: true, reload: async () => {} };
  },
}));

vi.mock("@/components/ui", () => ({
  Card: () => null,
  Kpi: () => null,
  PageHead: ({ children }: { children?: ReactNode }) => children ?? null,
  Pick: () => null,
  StaleNote: () => null,
}));
vi.mock("@/components/AppLink", () => ({ ExtLink: () => null, AppLink: () => null }));
vi.mock("@/components/Pager", () => ({ Pager: () => null }));
vi.mock("../trust/parts", () => ({
  Code: () => null, NotYet: () => null, PrLink: () => null, Table: () => null, Tag: () => null,
}));

import { FixesPage } from "./Fixes";

function shown(outcome: string): string | undefined {
  url.outcome = outcome;
  sent.outcome = undefined;
  renderToStaticMarkup(createElement(FixesPage));
  return sent.outcome;
}

it("sends a result from the address only when it is one of the page's own results", () => {
  expect(shown("cleared")).toBe("cleared");
  expect(shown("still_blocked")).toBe("still_blocked");
  expect(shown("")).toBe("");
  expect(shown("nope")).toBe("");
  // ?outcome=constructor (and the other inherited names) is not a result, so the API sees every result.
  expect(shown("constructor")).toBe("");
  expect(shown("toString")).toBe("");
  expect(shown("__proto__")).toBe("");
});
