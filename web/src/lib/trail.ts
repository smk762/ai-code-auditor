"use client";
// The list a detail page was opened from: its address (filters, sort and page are in it), the ids in the order shown,
// and how far down it was scrolled. Kept for this tab, so a detail page can step to the next item and return to
// the same view.
import { useSearchParams } from "next/navigation";
import { useEffect, useLayoutEffect, useRef, useSyncExternalStore } from "react";

export type Trail = { url: string; ids: string[] };

const KEY = (list: string) => `ai-audit-trail:${list}`;
const SCROLL = (url: string) => `ai-audit-scroll:${url}`;
const RETURN = "ai-audit-return";

const read = (key: string) => { try { return sessionStorage.getItem(key); } catch { return null; } };
const write = (key: string, value: string | null) => {
  try { if (value === null) sessionStorage.removeItem(key); else sessionStorage.setItem(key, value); } catch { /* blocked or full */ }
};

/** `/ui/packs?repo=forge&open=abc` → the list itself, without the item open over it. */
export function listUrl(pathname: string, search: string): string {
  const qs = new URLSearchParams(search);
  qs.delete("open");
  const q = qs.toString();
  return q ? `${pathname}?${q}` : pathname;
}

/** What to step to from `id`: null at either end, and both null when the list doesn't hold it. */
export function around(ids: readonly string[], id: string | null): { prev: string | null; next: string | null; at: number } {
  const at = id === null ? -1 : ids.indexOf(id);
  return { at, prev: at > 0 ? ids[at - 1] ?? null : null, next: at >= 0 ? ids[at + 1] ?? null : null };
}

export function parseTrail(raw: string | null, base: string): Trail | null {
  try {
    const t = JSON.parse(raw ?? "null") as Trail | null;
    // the address goes into a link: only one under the list's own path
    if (!t || !Array.isArray(t.ids) || !(t.url === base || t.url.startsWith(`${base}?`))) return null;
    return { url: t.url, ids: t.ids.map(String) };
  } catch {
    return null;
  }
}

/** Record the rows a list shows, in order, each time they or the address change (two filters can show the same rows). */
export function useRecordTrail(list: string, ids: readonly string[] | undefined) {
  const joined = ids?.join("\n");
  const search = useSearchParams().toString();
  useEffect(() => {
    if (joined === undefined) return;
    write(KEY(list), JSON.stringify({ url: listUrl(location.pathname, search), ids: joined ? joined.split("\n") : [] }));
  }, [list, joined, search]);
}

const never = () => () => {};
/** The last list recorded under `list`, whose address is `base`. */
export function useTrail(list: string, base: string): Trail | null {
  const raw = useSyncExternalStore(never, () => read(KEY(list)), () => null);
  return parseTrail(raw, base);
}

/** Called as a link back to a list is followed: the list then opens where it was, not at its top. */
export const markReturn = (url: string) => write(RETURN, url);

let popped = false; // the last in-app move was Back or Forward
if (typeof window !== "undefined") window.addEventListener("popstate", () => { popped = true; setTimeout(() => { popped = false; }, 1000); });

function returning(url: string): boolean {
  if (read(RETURN) === url) { write(RETURN, null); return true; }
  if (popped) return true;
  const nav = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
  return nav?.type === "back_forward" && performance.now() < 10_000;
}

/** Keep a list's scroll position and put it back on return, once its rows (`ready`) give the page its height. */
export function useScrollMemory(ready: boolean) {
  const back = useRef<boolean | null>(null);
  useLayoutEffect(() => {
    if (back.current === null) back.current = returning(listUrl(location.pathname, location.search));
    if (!ready || !back.current) return;
    back.current = false;
    const y = Number(read(SCROLL(listUrl(location.pathname, location.search))) ?? 0);
    if (y > 0) window.scrollTo(0, y);
  }, [ready]);
  useEffect(() => {
    const path = location.pathname;
    let frame = 0;
    const save = () => {
      if (back.current !== false) return; // a restore still pending: don't overwrite the saved position with 0
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        if (location.pathname === path) write(SCROLL(listUrl(path, location.search)), String(Math.round(window.scrollY)));
      });
    };
    window.addEventListener("scroll", save, { passive: true });
    return () => { cancelAnimationFrame(frame); window.removeEventListener("scroll", save); };
  }, []);
}
