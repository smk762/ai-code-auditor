// The architecture page used to hold all four parts, each with an anchor. A saved link to one leads to its own page.
const EXTRACTION = "/ui/architecture/extraction";
const PARTS: Record<string, string> = {
  extraction: EXTRACTION, "x-chips": EXTRACTION, "x-prompt": EXTRACTION,
  cycles: "/ui/architecture/cycles", "c-chips": "/ui/architecture/cycles",
  proposals: "/ui/architecture/patterns", patterns: "/ui/architecture/patterns",
};

/** Where an old address of /ui/architecture leads now, or null when it is still this page. `?view=` was the
 *  extraction list's filter. */
export function movedTo(hash: string, search: string): string | null {
  const view = new URLSearchParams(search).get("view");
  const part = hash.replace(/^#/, "");
  const to = Object.hasOwn(PARTS, part) ? PARTS[part] : !part && view ? EXTRACTION : undefined;
  if (!to) return null;
  return to === EXTRACTION && view ? `${to}?${new URLSearchParams({ view })}` : to;
}
