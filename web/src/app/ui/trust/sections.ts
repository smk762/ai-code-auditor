"use client";
// The trust page and the policy page were one long page each, with a `#section` per part. Links to those sections are
// in issues, timers and notes, so each old id still leads to the part's own page.
import { useRouter } from "next/navigation";
import { useEffect } from "react";

// A card's old id leads to what is in it, and the two copy forms to the line they build: those ids are gone.
const NOW: Record<string, string> = { "merge-form": "merge-line", "tag-form": "tag-line", tagging: "tag-grants-head" };
const at = (page: string, ids: string) =>
  Object.fromEntries(ids.split(" ").map((id) => [id, `${page}#${NOW[id] ?? id.replace(/-card$/, "")}`]));

/** Old id on /ui/trust → where that part is now. */
export const TRUST_SECTIONS: Record<string, string> = {
  ...at("/ui/trust/gates", "kpis gates-card gates exit trend history"),
  ...at("/ui/trust/policy/tag-grants", "tagging tag-levels tag-grants tag-next tag-recent tag-nightly"),
  ...at("/ui/trust/harness-changes", "changes-card changes spendgain-card spendgain"),
  ...at("/ui/trust/gates", "repos causes-card causes fidelity-card fidelity runtime-card runtime recur"),
  ...at("/ui/agents/tokens", "actions-card actions"),
  ...at("/ui/prs/agents", "prs"),
  ...at("/ui/findings/trends", "flow"),
  ...at("/ui/trust/comparisons", "comparisons-card comparisons"),
};

/** Old id on /ui/trust/activity, which leads to the gates (where the packs that came back are) → where the rest went. */
export const ACTIVITY_SECTIONS: Record<string, string> = {
  ...at("/ui/prs/agents", "prs opened"),
  ...at("/ui/findings/trends", "flow"),
  ...at("/ui/agents/tokens", "actions"),
};

/** Old id on /ui/trust/policy → where that part is now. */
export const POLICY_SECTIONS: Record<string, string> = {
  state: "/ui/trust", units: "/ui/trust",
  ...at("/ui/trust/gates", "gates-card gates"),
  ...at("/ui/trust/policy/merge-grants", "grants grant-form merge-form merge-conditions merge-who merge-line"),
  ...at("/ui/trust/policy/tag-grants", "tag-grants tag-grants-head tag-form tag-grant-form tag-conditions tag-line"),
};

export const movedTo = (map: Record<string, string>, hash: string): string | null => {
  const id = hash.replace(/^#/, "");
  return Object.hasOwn(map, id) ? map[id] ?? null : null;
};

/** The old page's id for a unit's part, as its links spelt it. */
export const unitHash = (unit: string) => `#unit-${unit.replace(/[^A-Za-z0-9_-]/g, "_")}`;

export function useMovedSections(map: Record<string, string>) {
  const router = useRouter();
  useEffect(() => {
    const go = () => { const to = movedTo(map, window.location.hash); if (to) router.replace(to); };
    go();
    window.addEventListener("hashchange", go);
    return () => window.removeEventListener("hashchange", go);
  }, [map, router]);
}

/** Scroll to the section the address names once the page has its data: before that the section isn't there. */
export function useSection(ready: boolean) {
  useEffect(() => {
    if (ready && window.location.hash) document.getElementById(window.location.hash.slice(1))?.scrollIntoView();
  }, [ready]);
}
