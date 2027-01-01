import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test, vi } from "vitest";

const { sent, captured } = vi.hoisted(() => ({
  sent: [] as Array<{ path: string; body: unknown }>,
  captured: { save: null as null | ((id: string, label: string, note: string) => Promise<unknown>) },
}));

vi.mock("@/lib/api", () => ({
  send: async (_method: string, path: string, _params: unknown, body: unknown) => {
    sent.push({ path, body });
    return { by: "tester", note: "", at: "2026-12-29T00:00:00Z" };
  },
  useApi: (path: string, params?: { query?: { index?: boolean; id?: string } }) => {
    if (path === "/audit/trust/harm-candidates.json" && params?.query?.index) {
      return {
        data: {
          index: [{ id: "item-1", label: "harmful" }, { id: "item-2", label: null }],
          items: [
            { id: "item-1", fix: "deadbeef1234", repo: "demo", pr: "https://github.com/o/r/pull/1", number: 1, counts: true },
          ],
          labels: [{ id: "harmful", text: "Harmful" }],
        },
        error: "",
        loading: false,
        reload: async () => {},
      };
    }
    if (path === "/audit/trust/harm-candidates.json" && params?.query?.id === "item-2") {
      return {
        data: {
          items: [{ id: "item-2", fix: null, repo: "demo", pr: "https://github.com/o/r/pull/2", number: 2, counts: true }],
        },
        error: "",
        loading: false,
        reload: async () => {},
      };
    }
    return { data: undefined, error: "", loading: false, reload: async () => {} };
  },
}));

vi.mock("../labelling/queue", () => ({
  useLabelQueue: () => ({
    current: { id: "item-2", label: null },
    next: null,
    rows: [{ id: "item-1", label: "harmful" }, { id: "item-2", label: null }],
    waitingOnly: false,
    go: () => {},
    store: { get: () => ({ saved: {} }) },
    state: { failed: {}, saving: null },
  }),
}));

vi.mock("../labelling/LabelPage", () => ({
  LabelPage: (p: { save: (id: string, label: string, note: string) => Promise<unknown> }) => {
    captured.save = p.save;
    return createElement("div", null, "mock-label-page");
  },
  Code: () => null,
  Meta: () => null,
  numbered: (xs: unknown[]) => xs,
}));

import { HarmPage } from "./HarmPage";

test("relabelling a different item preserves its stored fix commit instead of sending empty string", async () => {
  sent.length = 0;
  captured.save = null;
  renderToStaticMarkup(createElement(HarmPage));
  expect(captured.save).not.toBeNull();
  await captured.save!("item-1", "incomplete", "relabelled");
  expect(sent).toEqual([
    {
      path: "/audit/trust/harm-labels",
      body: { id: "item-1", label: "incomplete", note: "relabelled", fix: "deadbeef1234" },
    },
  ]);
});
