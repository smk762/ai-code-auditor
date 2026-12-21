import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createElement, type ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test, vi } from "vitest";

// The page reads /audit/pack-savings.json. A negative saving_vs_targeted used to be clamped to an empty bar.
const report = vi.hoisted(() => ({
  generated_at: "2026-11-20T02:40:00Z",
  method: "chars/4",
  token_budget: 10000,
  pack_count: 3,
  summary: {
    repos: 3, bundle_tokens: 1, targeted_tokens: 1, source_tokens: 1, orientation_tokens: 1,
    median_saving_vs_targeted: 0, session_saving: 0, saving_vs_source: 0, repos_with_broken_imports: [] as string[],
  },
  per_pack: { packs: 0, median_file_to_brief: null, p25_file_to_brief: null, p75_file_to_brief: null },
  repos: [
    { repo: "loss", bundle_tokens: 125, targeted_tokens: 100, source_tokens: 1, orientation_tokens: 0, broken_imports: [] as string[], specialists_in_bundle: 0, specialist_candidates: 0, saving_vs_targeted: -0.25, saving_vs_source: 0 },
    { repo: "flat", bundle_tokens: 100, targeted_tokens: 100, source_tokens: 1, orientation_tokens: 0, broken_imports: [] as string[], specialists_in_bundle: 0, specialist_candidates: 0, saving_vs_targeted: 0, saving_vs_source: 0 },
    { repo: "gain", bundle_tokens: 50, targeted_tokens: 100, source_tokens: 1, orientation_tokens: 0, broken_imports: [] as string[], specialists_in_bundle: 0, specialist_candidates: 0, saving_vs_targeted: 0.5, saving_vs_source: 0 },
  ],
}));

vi.mock("@/components/Chart", () => ({ Chart: () => null, token: () => "" }));
vi.mock("next/link", async () => {
  const { createElement: h } = await import("react");
  return { default: ({ href, children }: { href: string; children?: ReactNode }) => h("a", { href }, children) };
});
vi.mock("next/navigation", () => ({
  usePathname: () => "/ui/pack-savings",
  useSearchParams: () => new URLSearchParams(),
}));
vi.mock("@/lib/api", () => ({
  useApi: (_path: string, params?: { query?: { history?: boolean } }) => (
    params?.query?.history
      ? { data: undefined, error: "", loading: false, reload: async () => {} }
      : { data: report, error: "", loading: false, reload: async () => {} }
  ),
}));

import { SavingsPage } from "./SavingsPage";

function row(html: string, repo: string): string {
  const at = html.indexOf(`>${repo}<`);
  const end = html.indexOf("</tr>", at);
  return at < 0 || end < 0 ? "" : html.slice(at, end);
}

test("a pack-savings token count just under a million renders as 1.00M, not 1000k", () => {
  const repo = report.repos[0];
  if (!repo) throw new Error("fixture missing a repo");
  const saved = repo.bundle_tokens;
  repo.bundle_tokens = 999_500;
  try {
    const html = renderToStaticMarkup(createElement(SavingsPage));
    const loss = row(html, "loss");
    expect(loss).toContain("1.00M");
    expect(loss).not.toContain("1000k");
  } finally {
    repo.bundle_tokens = saved;
  }
});

test("a repo that costs more than its targeted reading shows a negative bar, not an empty one", () => {
  const html = renderToStaticMarkup(createElement(SavingsPage));
  const loss = row(html, "loss");
  const flat = row(html, "flat");
  const gain = row(html, "gain");
  expect(loss).toContain('data-sign="neg"');
  expect(loss).toContain("fill neg");
  expect(loss).toMatch(/width:\s*25%/);
  expect(loss).toContain("-25%");
  expect(flat).toContain('data-sign="zero"');
  expect(flat).toMatch(/width:\s*0%/);
  expect(flat).not.toContain("fill neg");
  expect(gain).toContain('data-sign="pos"');
  expect(gain).toMatch(/width:\s*50%/);
  expect(gain).not.toContain("fill neg");
});

test("saving vs targeted aligns as a number, like its sibling saving column", () => {
  const html = renderToStaticMarkup(createElement(SavingsPage));
  const head = html.slice(html.indexOf("<thead>"), html.indexOf("</thead>"));
  const cell = (label: string) => {
    const at = head.indexOf(`>${label}<`);
    return head.slice(head.lastIndexOf("<th", at), head.indexOf("</th>", at));
  };
  // The header class comes from SORTS[k].num. A false flag drops the numeric alignment the sibling keeps.
  expect(cell("Saving vs targeted")).toContain('class="num"');
  expect(cell("vs source")).toContain('class="num"');
});

test("the negative bar is coloured as a regression, and the width is not clamped at zero", () => {
  const dir = import.meta.dirname;
  const page = readFileSync(join(dir, "SavingsPage.tsx"), "utf8");
  const css = readFileSync(join(dir, "savings.css"), "utf8");
  expect(page).not.toContain("Math.max(0,");
  expect(css).toMatch(/\.fill\.neg\s*\{[^}]*var\(--critical\)/);
  expect(css).toContain('justify-content: flex-end');
});
