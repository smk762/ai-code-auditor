import { createElement as h } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  usePathname: () => "/ui/findings",
  useSearchParams: () => new URLSearchParams(),
}));

import { SeverityByRepo, type List } from "./Matrix";

describe("SeverityByRepo headline", () => {
  it("counts a repo that dropped out entirely and leaves out a first-scan repo", () => {
    const data = {
      total: 8,
      matrix: { a: { HIGH: 3 }, fresh: { LOW: 5 } },
      matrix_prev: { a: { HIGH: 1 }, gone: { HIGH: 4 } },
      delta: { first_scan_repos: ["fresh"] },
      trend: {},
      trend_all: [],
    } as unknown as List;
    const html = renderToStaticMarkup(h(SeverityByRepo, { data, repo: "", severity: "", pick: () => {} }));
    // a: +2, gone: -4, fresh excluded
    expect(html).toContain("delta-down\">−2<");
  });
});
