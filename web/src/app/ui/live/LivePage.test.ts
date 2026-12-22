import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test, vi } from "vitest";

// The Live page's finished list waits on the running-runs read: that read is skipped until it has data, so a failure
// leaves the finished read with no data and no error. The Finished card must be told about that read, or an empty
// list says "Loading…" forever.
const { reads, LIVE_ERROR } = vi.hoisted(() => {
  const LIVE_ERROR = "503 the running-runs read failed";
  return {
    LIVE_ERROR,
    reads: {
      live: { data: undefined as unknown, error: LIVE_ERROR },
      done: { data: undefined as unknown, error: "" },
    },
  };
});

vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});
vi.mock("next/navigation", () => ({ usePathname: () => "/ui/live" }));
vi.mock("@/lib/api", () => ({
  useApi: (path: string, params?: { query?: { status?: string } }, opts?: { skip?: boolean }) => {
    const idle = { data: undefined, error: "", loading: false, reload: async () => {} };
    if (opts?.skip) return idle; // a skipped read has not failed and has not answered
    if (path === "/audit/timers.json") return { data: { units: [], generated_at: "2026-11-20T14:00:00Z" }, error: "", loading: false, reload: async () => {} };
    if (path === "/audit/standing-agents.json") return { data: { agents: [] }, error: "", loading: false, reload: async () => {} };
    if (path === "/audit/work/queue.json") return { data: { rows: [], total: 0 }, error: "", loading: false, reload: async () => {} };
    if (path === "/audit/runs.json" && params?.query?.status === "running") {
      return { data: reads.live.data, error: reads.live.error, loading: reads.live.data === undefined && !reads.live.error, reload: async () => {} };
    }
    if (path === "/audit/runs.json") {
      return { data: reads.done.data, error: reads.done.error, loading: reads.done.data === undefined && !reads.done.error, reload: async () => {} };
    }
    return idle;
  },
}));

import { LivePage } from "./LivePage";

function finishedCard(): string {
  const html = renderToStaticMarkup(createElement(LivePage));
  const title = html.indexOf("Finished in the last");
  const section = title < 0 ? -1 : html.lastIndexOf("<section", title);
  return section < 0 ? "" : html.slice(section);
}

test("a failed running-runs read shows on the Finished card, not an endless Loading", () => {
  reads.live = { data: undefined, error: LIVE_ERROR };
  reads.done = { data: undefined, error: "" };
  const card = finishedCard();
  expect(card).toContain(`Could not load this: ${LIVE_ERROR}`);
  expect(card).not.toContain("Loading");
});

test("an empty finished list still says nothing finished once the running-runs read has answered", () => {
  reads.live = { data: { runs: [], total: 0, statuses: {} }, error: "" };
  reads.done = { data: { runs: [], total: 0 }, error: "" };
  const card = finishedCard();
  expect(card).toContain("Nothing finished in the last day.");
  expect(card).not.toContain("Could not load this");
  expect(card).not.toContain("Loading");
});

test("a running pipeline run shows how far along it is, as a bar and in words", () => {
  reads.live = { data: { runs: [{ run_id: "r1", pipeline: "repo-audit", status: "running", started_at: new Date(Date.now() - 600_000).toISOString(), current_stage: "scan", repos_total: 4, repos_completed: 1 }], total: 1, statuses: { running: 1 } }, error: "" };
  reads.done = { data: { runs: [], total: 0 }, error: "" };
  const html = renderToStaticMarkup(createElement(LivePage));
  expect(html).toContain('role="img" aria-label="1 of 4 repos done"');
  expect(html).toContain("Running now (1)");
});
