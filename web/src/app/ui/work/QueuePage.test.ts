import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

// The address bar is the way in: /ui/work?sort= is what useUrlState hands the page, and what it forwards to the
// queue read. `in` on the sorts map took inherited keys, so sort=toString was sent on as a sort (and SORTS[sort]
// drew a function in the header) instead of being defaulted.
const url = vi.hoisted(() => ({ sort: "" }));
const sent = vi.hoisted(() => ({ sort: undefined as string | undefined }));

vi.mock("next/navigation", () => ({
  usePathname: () => "/ui/work",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});
vi.mock("@/lib/location", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/location")>()),
  useUrlState: () => ({
    state: { repo: "", show: "", q: "", kind: "", severity: "", cls: "", layer: "", sort: url.sort, status: "", cols: "", offset: "0" },
    set: () => {},
    push: () => {},
  }),
}));
vi.mock("@/lib/api", () => ({
  useApi: (_path: string, params?: { query?: { sort?: string } }) => {
    sent.sort = params?.query?.sort;
    return { data: undefined, error: "", loading: true, reload: async () => {} };
  },
}));
vi.mock("@/components/Chart", () => ({ Chart: () => null, token: () => "" }));

import { isSort, QueuePage } from "./QueuePage";

function read(sort: string): string | undefined {
  url.sort = sort;
  sent.sort = undefined;
  renderToStaticMarkup(createElement(QueuePage));
  return sent.sort;
}

describe("the order the work list is read in", () => {
  it("takes the sorts it knows, and the packs list's old names for them", () => {
    expect(read("severity")).toBe("severity");
    expect(read("updated")).toBe("updated");
    expect(read("found")).toBe("found");
    expect(read("priority")).toBe("severity");
    expect(read("moved")).toBe("updated");
  });
  it("defaults anything else, inherited Object keys included", () => {
    for (const s of ["toString", "constructor", "__proto__", "hasOwnProperty", "nonsense", ""]) expect(read(s)).toBe("severity");
  });
  it("does not take an inherited key as a sort", () => {
    for (const s of ["toString", "constructor", "__proto__", "valueOf"]) expect(isSort(s)).toBe(false);
    for (const s of ["severity", "updated", "found"]) expect(isSort(s)).toBe(true);
  });
});
