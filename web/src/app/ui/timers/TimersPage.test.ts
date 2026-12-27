import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test, vi } from "vitest";

// The way in is the snapshot the page reads (GET /audit/timers.json, written by `ai-audit timers`), opened at one job
// through the address bar's `?open=`. A successful job's exit code is 0, and 0 is falsy: JobDetail's
// `{u.exit_status && ` (exit ${u.exit_status})`}` handed that 0 to React, which renders it as the text "0" glued onto
// the last result ("success0"). It has to be shown as "(exit 0)", or left out when there is no code.
const OPEN = vi.hoisted(() => ({ id: "ai-audit-demo" }));

vi.mock("next/navigation", () => ({
  usePathname: () => "/ui/timers",
  useSearchParams: () => new URLSearchParams(`open=${OPEN.id}`),
}));
vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});
vi.mock("@/lib/location", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/location")>()),
  useUrlState: () => ({ state: { open: OPEN.id }, set: () => {}, push: () => {} }),
}));

/** The fields JobDetail and the job table read, for one job whose last run succeeded. */
const unit = (exit_status: unknown) => ({
  unit: OPEN.id, description: "a demo job", health: "ok", paused: "", state: "inactive", result: "success",
  exit_status, last_start: "", last_exit: "", schedule: "", started_by: "", started_when: "", enabled: true,
  last_trigger: "", next_run: "", runs: [], counts: { success: 3, failed: 0, skipped: 0 }, median_s: null,
  stats: { summary: null, link: null, at: null },
});

const snapshot = vi.hoisted(() => ({ units: [] as unknown[] }));
vi.mock("@/lib/api", () => ({
  useApi: (path: string) => {
    const idle = { data: undefined, error: "", loading: false, reload: async () => {} };
    if (path === "/audit/timers.json") {
      return { data: { generated_at: "2026-11-20T14:00:00+00:00", run_days: 2, units: snapshot.units }, error: "", loading: false, reload: async () => {} };
    }
    if (path === "/audit/alerts.json") return { data: { alerts: [], ran_at: "" }, error: "", loading: false, reload: async () => {} };
    if (path === "/audit/standing-agents.json") return { data: { agents: [] }, error: "", loading: false, reload: async () => {} };
    return idle;
  },
}));

import { TimersPage } from "./TimersPage";

const detail = (exit_status: unknown): string => {
  snapshot.units = [unit(exit_status)];
  return renderToStaticMarkup(createElement(TimersPage));
};

test("a successful job's exit code 0 is shown as (exit 0), not glued on as a stray 0", () => {
  const html = detail(0);
  expect(html).toContain("(exit 0)");
  expect(html).not.toMatch(/success(?:<!-- -->)*0/);
});

test("a job with no exit code shows its last result alone", () => {
  const html = detail("");
  expect(html).toContain("last result success");
  expect(html).not.toContain("(exit");
});
