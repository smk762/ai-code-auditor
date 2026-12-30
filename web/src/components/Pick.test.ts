import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";

// The way in is a page's filter state, which comes from the address bar (useUrlState) with an empty default, on a
// filter with no "all" option (e.g. RunsPage's Show, QueuePage's Order). A select whose value is "" with no option of
// that value makes the browser draw the first key, while the filter goes on using "".
vi.mock("next/navigation", () => ({
  usePathname: () => "/ui/runs",
  useSearchParams: () => new URLSearchParams(),
}));

import { Pick } from "./ui";

function markup(props: { value: string; all?: string | null; names?: Record<string, string> }): string {
  return renderToStaticMarkup(createElement(Pick, {
    label: "Show", onChange: () => {}, options: { 50: null, 100: 200 }, ...props,
  }));
}

describe("Pick", () => {
  it("gives an empty value an option of its own when there is no all option", () => {
    const html = markup({ value: "", all: null });
    // An option for "" exists, so the choice drawn matches the "" the filter uses...
    expect(html).toContain('<option value=""');
    // ...and it comes first, ahead of the keys the browser used to draw in its place.
    expect(html.indexOf('<option value=""')).toBeLessThan(html.indexOf('<option value="50"'));
    // The browser is not left drawing a key as chosen instead: React marks no key selected for "".
    expect(html).not.toMatch(/<option value="50"[^>]*selected/);
  });

  it("keeps the all option, and only one blank option, when all is given", () => {
    const html = markup({ value: "", all: "any repo" });
    expect(html.match(/<option value=""/g)).toHaveLength(1);
    expect(html).toContain("any repo");
  });

  it("still keeps a value the facets don't list, all or no all", () => {
    for (const all of ["all", null]) {
      const html = markup({ value: "200", all, names: { 200: "the newest" } });
      expect(html).toMatch(/<option value="200"[^>]*>the newest</);
      expect(html).not.toMatch(/<option value=""[^>]*>—<\/option>/);  // the blank placeholder, not the all option
    }
  });
});
