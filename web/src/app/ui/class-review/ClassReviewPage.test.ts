import { readFileSync } from "node:fs";
import { join } from "node:path";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { expect, test, vi } from "vitest";
import type { Json } from "@/lib/api";

type Review = Json<"/audit/class-review.json">;
const base = JSON.parse(readFileSync(join(import.meta.dirname, "..", "..", "..", "..", "fixtures", "labelling", "class-review.json"), "utf8")) as Review;
const state = vi.hoisted(() => ({ data: undefined as unknown }));

vi.mock("@/components/Chart", () => ({ Chart: () => null }));
vi.mock("next/navigation", () => ({ usePathname: () => "/ui/class-review", useSearchParams: () => new URLSearchParams() }));
vi.mock("@/lib/api", () => ({ useApi: () => ({ data: state.data, error: "", loading: false, reload: async () => {} }) }));

import { ClassReviewPage } from "./ClassReviewPage";

test("a split class lists its groups, largest first, and only counts the packs on their own", () => {
  // the report puts every pack of a class in one group, so a pack close to no other is a group of one
  const first = base.split[0]!;
  const packs = first.groups.flatMap((g) => g.packs).slice(0, 7);
  const cut = (from: number, to: number) => ({ size: to - from, packs: packs.slice(from, to) });
  state.data = { ...base, suggestions: [], new_class: [], boundary: [], split: [{ ...first, packs: 7, groups: [cut(0, 1), cut(1, 3), cut(3, 4), cut(4, 7)] }] };
  const html = renderToStaticMarkup(createElement(ClassReviewPage));
  const text = html.replace(/<[^>]+>/g, "");
  expect(text).toContain("(7 packs) falls into groups of 3, 2, with 2 on their own");
  const listed = packs.map((p) => html.includes(`/ui/packs/${p.pack_id}"`));
  expect(listed).toEqual([false, true, true, false, true, true, true]);
});
