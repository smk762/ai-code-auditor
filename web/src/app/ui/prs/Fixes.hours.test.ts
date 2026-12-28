import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, it, vi } from "vitest";

// The way in is GET /audit/prs/fixes.json, which the page reads with useApi; the value below is what the page renders
// as its timed-blocked figure. 0.995 h rounds to 60 minutes, so the page used to say "60 min" for a whole hour.
const HOURS = 0.995;

vi.mock("@/lib/location", () => ({
  useUrlState: () => ({
    state: { days: "30", agent: "", outcome: "", offset: "0" },
    set: () => {},
    push: () => {},
  }),
}));

vi.mock("@/lib/api", () => ({
  useApi: () => ({
    data: {
      generated_at: "2026-01-10T12:00:00+00:00",
      days: 30,
      totals: { sessions: 1, prs: 1, cleared: 1, still_blocked: 0, handed_over: 0, failed: 0, closed: 0, waiting: 0, unknown: 0, judged: 1, cleared_rate: 1, usd: 0.95, usd_per_cleared: 0.95 },
      blocked: { cleared: 1, open: 0, cleared_without_session: 0, hours_median: HOURS },
      agents: [{
        agent: "fix-loop:grok-4.7", sessions: 1, prs: 1, cleared: 1, still_blocked: 0, handed_over: 0, failed: 0,
        closed: 0, waiting: 0, unknown: 0, judged: 1, cleared_rate: 1, usd: 0.95, usd_per_cleared: 0.95,
        blocked_hours_median: HOURS,
      }],
      fixes: [{
        url: "https://github.com/acme/lantern/pull/212", repo: "lantern", number: 212, was: "red", kind: "fix",
        agent: "fix-loop:grok-4.7", author: "", started_at: "2026-01-10T09:30:00+00:00", minutes: 5.6, usd: 0.95,
        billing: "api", outcome: "cleared", cleared_at: "2026-01-10T10:00:00+00:00", blocked_hours: HOURS,
        pr_state: "green", result: "pushed the missing import", session_id: "s-212", bot: "red_ci_bot",
      }],
      total: 1,
      limit: 50,
      offset: 0,
      bots: [],
    },
    error: "",
    loading: false,
    reload: async () => {},
  }),
}));

vi.mock("@/components/ui", () => ({
  Card: ({ title, children }: { title?: ReactNode; children?: ReactNode }) => createElement("section", null, title, children),
  Kpi: ({ label, value }: { label?: ReactNode; value?: ReactNode }) => createElement("div", null, label, ": ", value),
  PageHead: ({ children }: { children?: ReactNode }) => children ?? null,
  Pick: () => null,
  StaleNote: () => null,
}));
vi.mock("@/components/AppLink", () => ({ ExtLink: () => null, AppLink: () => null }));
vi.mock("@/components/Pager", () => ({ Pager: () => null }));
vi.mock("@/components/DataTable", () => ({ DataTable: () => null }));
vi.mock("@/components/StackBar", () => ({ StackBar: () => null }));
vi.mock("@/components/ViewData", () => ({ ViewData: () => null }));
vi.mock("../trust/parts", () => ({
  Code: () => null, NotYet: () => null, PrLink: () => null, Table: () => null, Tag: () => null,
}));

import { FixesPage } from "./Fixes";

it("shows an hour of blocked time as hours, never as 60 min", () => {
  const html = renderToStaticMarkup(createElement(FixesPage));
  expect(html).toContain("1.0 h");
  expect(html).not.toContain("60 min");
});
