import { DYNAMIC, STATIC } from "../../routes.mjs";

/** A URL from the API that may go in an href: https only, so a stored `javascript:` URL is never a link. */
export function safeUrl(url: string | null | undefined): string | null {
  try {
    const u = new URL(String(url));
    return u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}

/** Whether the app can open `href` without a page load: one of its own pages, with no id in the path. A detail page
 *  is one placeholder file served for any id, so it loads afresh (its data is what takes the time either way). */
export function isAppPage(href: string): boolean {
  return (STATIC as readonly string[]).includes(href.split(/[?#]/, 1)[0] ?? "");
}

export const runUrl = (id: string) => `/ui/runs/${encodeURIComponent(id)}`;
export const packUrl = (id: string) => `/ui/packs/${encodeURIComponent(id)}`;
export const findingsUrl = (query: Record<string, string>) => `/ui/findings?${new URLSearchParams(query)}`;

export { DYNAMIC, STATIC };
