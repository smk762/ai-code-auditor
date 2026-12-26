import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test, vi } from "vitest";
import type { Json } from "@/lib/api";

type Comparisons = Json<"/audit/trust/comparisons.json">;

const fixturePath = join(import.meta.dirname, "..", "..", "..", "..", "..", "fixtures", "trust", "comparisons.json");
const base = JSON.parse(readFileSync(fixturePath, "utf8")) as Comparisons;
const state = vi.hoisted(() => ({ data: undefined as Comparisons | undefined }));
const chartLabels = vi.hoisted(() => [] as string[]);

vi.mock("@/components/Chart", () => ({ Chart: ({ label }: { label: string }) => { chartLabels.push(label); return null; } }));
vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});
vi.mock("next/navigation", () => ({
  usePathname: () => "/ui/trust/comparisons",
  useSearchParams: () => new URLSearchParams(),
  useRouter: () => ({ replace: () => {}, push: () => {} }),
}));
vi.mock("@/lib/api", () => ({
  useApi: (path: string) => (
    path === "/audit/trust/comparisons.json"
      ? { data: state.data, error: "", loading: false, reload: async () => {} }
      : { data: undefined, error: "", loading: false, reload: async () => {} }
  ),
}));
vi.mock("@/lib/format", async () => {
  const actual = await vi.importActual<typeof import("@/lib/format")>("@/lib/format");
  return { ...actual, int: (value: number | null | undefined) => value == null ? "NaN" : actual.int(value) };
});

import { ComparisonsPage } from "./ComparisonsPage";

function costSection(html: string): string {
  const start = html.indexOf("<h3>Cost per resolved pack</h3>");
  const end = html.indexOf('<div class="chart-foot">', start);
  return start < 0 || end < 0 ? "" : html.slice(start, end);
}

test("arms with no resolved packs do not plot as a $0 cost bar", () => {
  const report = structuredClone(base);
  const comp = report.comparisons[0];
  const zeroArm = comp?.arms[1];
  if (!comp || !zeroArm) throw new Error("fixture missing comparison arms");
  zeroArm.resolved = 0;
  zeroArm.resolve_rate = 0;
  zeroArm.cost.usd_per_resolved = null;
  zeroArm.cost.usd_per_resolved_interval = null;

  state.data = report;
  const html = renderToStaticMarkup(createElement(ComparisonsPage));
  const cost = costSection(html);

  expect(cost).toContain("claude-code:opus-demo");
  expect(cost).toContain("$0.38 · $12.50 in all");
  // Only the arm with resolved packs gets a bar; the arm with none gets no bar and is labelled as having no resolved packs.
  expect(cost.match(/class="track"/g)).toHaveLength(1);
  expect(cost).not.toContain("width:0%");
  expect(cost).toContain("fix-loop:grok-demo");
  expect(cost).toContain("no resolved packs · $12.50 in all");
  expect(cost).not.toContain("— · $12.50 in all");
});

test("missing outcome keys are labelled as zero", () => {
  const report = structuredClone(base);
  const arm = report.comparisons[0]?.arms[0];
  if (!arm) throw new Error("fixture missing comparison arm");
  delete (arm.outcomes as Record<string, number>).no_verdict;

  chartLabels.length = 0;
  state.data = report;
  renderToStaticMarkup(createElement(ComparisonsPage));

  const outcomeLabel = chartLabels.find((label) => label.startsWith("Attempted packs by outcome:"));
  expect(outcomeLabel).toContain("0 no verdict");
  expect(outcomeLabel).not.toContain("NaN");
  expect(outcomeLabel).not.toContain("undefined");
});

test("when no arm has resolved packs, no cost bars are drawn", () => {
  const report = structuredClone(base);
  for (const arm of report.comparisons[0]?.arms ?? []) {
    arm.resolved = 0;
    arm.resolve_rate = 0;
    arm.cost.usd = null;
    arm.cost.usd_per_resolved = null;
    arm.cost.usd_per_resolved_interval = null;
  }

  state.data = report;
  const html = renderToStaticMarkup(createElement(ComparisonsPage));
  const cost = costSection(html);

  expect(cost).not.toContain('class="bars"');
  expect(cost).not.toContain('class="track"');
  expect(cost).toContain("claude-code:opus-demo");
  expect(cost).toContain("fix-loop:grok-demo");
  expect(cost.match(/no resolved packs/g)).toHaveLength(2);
});
