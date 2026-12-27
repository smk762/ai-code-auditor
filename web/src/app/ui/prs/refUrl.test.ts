import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import { prsUrlFromParams } from "@/lib/links";

const params = new URLSearchParams("kind=a&kind=b&state=blocked");

vi.mock("next/navigation", () => ({ useSearchParams: () => params }));
vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});

import { Refs } from "./PrDetail";

describe("prsRefUrl", () => {
  it("keeps repeated filters while replacing the open PR", () => {
    const params = new URLSearchParams("kind=a&kind=b&state=blocked");
    expect(prsUrlFromParams(params, "forge#12")).toBe("/ui/prs?kind=a&kind=b&state=blocked&open=forge%2312");
  });

  it("keeps repeated filters when opening a referenced PR", () => {
    const html = renderToStaticMarkup(createElement(Refs, { refs: ["forge#12"], open: new Set(["forge#12"]) }));
    expect(html).toContain('href="/ui/prs?kind=a&amp;kind=b&amp;state=blocked&amp;open=forge%2312"');
  });
});
