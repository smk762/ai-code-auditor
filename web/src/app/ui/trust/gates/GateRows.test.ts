import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test, vi } from "vitest";

// The shaded "allowed" region says which side of a threshold the gate needs. Only the two operators the server
// sends have a known side; anything else must leave the region off rather than draw it on one side.
vi.mock("next/navigation", () => ({ usePathname: () => "/ui/trust/gates", useSearchParams: () => new URLSearchParams() }));
vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});

import { GateRows } from "./GateRows";

const gate = (op: string) => ({
  id: "recurrence", component: "scan", issue: 1, description: "Recurring findings stay fixed", op,
  threshold: 0.05, min_n: 40, informational: false, suspends_on_fail: false, status: "pass",
  value: 0.03, n: 50, note: "", source: "test", interval: null, bound_note: "",
});

const rows = (op: string) => renderToStaticMarkup(createElement(GateRows, { gates: [gate(op)] as never }));

test("a gate that needs at most its threshold shades the left of it", () => {
  expect(rows("<=")).toContain('<i class="allowed" style="left:0;width:50%"></i>');
});

test("a gate that needs at least its threshold shades the right of it", () => {
  expect(rows(">=")).toContain('<i class="allowed" style="left:50%;right:0"></i>');
});

test("a gate with an operator this build does not know shades no side", () => {
  const html = rows("<");
  expect(html).toContain('class="bullet"');
  expect(html).not.toContain('class="allowed"');
});
