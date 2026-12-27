import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

const currentParams = new URLSearchParams("kind=a&kind=b&state=blocked");

vi.mock("next/navigation", () => ({ useSearchParams: () => currentParams }));
vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});

import { Refs } from "./PrDetail";

describe("Refs", () => {
  it("preserves every repeated filter when linking to an open reference", () => {
    const html = renderToStaticMarkup(createElement(Refs, {
      refs: ["forge#12"],
      open: new Set(["forge#12"]),
    }));

    expect(html).toContain('href="/ui/prs?kind=a&amp;kind=b&amp;state=blocked&amp;open=forge%2312"');
  });
});
