"use client";
// What the address bar says. Filters, sort and the open item live in the URL, so Back, a reload and a shared link
// all land on the same view.
import { usePathname, useSearchParams } from "next/navigation";
import { useCallback, useMemo } from "react";

/** The id parts of a detail page's path, decoded: `/ui/wiki/forge/index` under `/ui/wiki` → ["forge", "index"].
 *  The exported page is a placeholder, so they come from the address bar, never from route params. */
export function idParts(pathname: string, base: string): string[] {
  if (!pathname.startsWith(`${base}/`)) return [];
  return pathname.slice(base.length + 1).split("/").filter(Boolean).map((p) => {
    try { return decodeURIComponent(p); } catch { return p; }
  });
}

export function usePathIds(base: string): string[] {
  useSearchParams(); // keeps this subtree out of the static HTML, where there is no address to read
  usePathname(); // re-read after an in-app navigation
  return idParts(typeof window === "undefined" ? "" : window.location.pathname, base);
}

type Patch = Record<string, string | number | null | undefined>;

/** The query string with `patch` applied: an empty value, or one equal to its default, is left out. */
export function patched(current: string, patch: Patch, defaults: Record<string, string> = {}): string {
  const qs = new URLSearchParams(current);
  for (const [k, v] of Object.entries(patch)) {
    const s = v == null ? "" : String(v);
    if (s === "" || s === defaults[k]) qs.delete(k); else qs.set(k, s);
  }
  return qs.toString();
}

/** Address changes asked for while the browser is still going back: made once it has landed, on that entry. */
let landing: (() => void)[] | null = null;

/** Go back one history entry. `history.back()` lands later, so a change to the address made right after it would
 *  be written to the entry being left and lost: `write` holds such a change until the browser has landed. */
export function back() {
  if (landing) return;
  landing = [];
  const land = () => {
    window.removeEventListener("popstate", land);
    clearTimeout(late);
    const held = landing ?? [];
    landing = null;
    for (const change of held) change();
  };
  const late = setTimeout(land, 1000); // nothing to go back to: don't hold changes for ever
  window.addEventListener("popstate", land);
  window.history.back();
}

/** Apply `patch` to the address: a new history entry with `push`, else in place. */
export function write(patch: Patch, push: boolean, defaults: Record<string, string> = {}) {
  if (landing) { landing.push(() => write(patch, push, defaults)); return; }
  const qs = patched(window.location.search, patch, defaults);
  const url = `${window.location.pathname}${qs ? `?${qs}` : ""}${window.location.hash}`;
  if (push) window.history.pushState(null, "", url); else window.history.replaceState(null, "", url);
}

/** Query-string state with defaults. `set` replaces the history entry (a filter); `push` adds one, so Back undoes it
 *  (opening an item). */
export function useUrlState<D extends Record<string, string>>(defaults: D) {
  const params = useSearchParams();
  const search = params.toString();
  const key = JSON.stringify(defaults);
  const state = useMemo(() => {
    const d = JSON.parse(key) as Record<string, string>;
    const now = new URLSearchParams(search);
    return Object.fromEntries(Object.entries(d).map(([k, v]) => [k, now.get(k) ?? v])) as { [K in keyof D]: string };
  }, [key, search]);
  const go = useCallback((patch: Partial<Record<keyof D, string | number | null>>, push: boolean) => {
    write(patch as Patch, push, JSON.parse(key) as Record<string, string>);
  }, [key]);
  const set = useCallback((patch: Partial<Record<keyof D, string | number | null>>) => go(patch, false), [go]);
  const push = useCallback((patch: Partial<Record<keyof D, string | number | null>>) => go(patch, true), [go]);
  return { state, set, push };
}
