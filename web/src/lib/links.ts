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

/** Whether `url` is a path on this site, read as a browser reads it: "//host" and "/\host" both name another site,
 *  also with a tab or a line break between the slashes. */
export function isSitePath(url: string): boolean {
  try {
    return url.startsWith("/") && new URL(url, "http://here.invalid").origin === "http://here.invalid";
  } catch {
    return false;
  }
}

/** Whether the app can open `href` without a page load: one of its own pages, with no id in the path. A detail page
 *  is one placeholder file served for any id, so it loads afresh (its data is what takes the time either way). */
export function isAppPage(href: string): boolean {
  return (STATIC as readonly string[]).includes(href.split(/[?#]/, 1)[0] ?? "");
}

export const runUrl = (id: string) => `/ui/runs/${encodeURIComponent(id)}`;
export const repoUrl = (name: string) => `/ui/repos/${encodeURIComponent(name)}`;
export const wikiUrl = (repo: string, page = "") => `/ui/wiki/${encodeURIComponent(repo)}${page ? `/${encodeURIComponent(page)}` : ""}`;
export const reportUrl = (name: string) => `/ui/reports/${encodeURIComponent(name)}`;
export const prsUrl = (query: Record<string, string> = {}) => { const q = new URLSearchParams(query).toString(); return q ? `/ui/prs?${q}` : "/ui/prs"; };
/** The Work list, filtered: it lists the work, never the world-model layer, unless `layer` says so. */
export const packsUrl = (query: Record<string, string>) => `/ui/work?${new URLSearchParams(query)}`;
/** The open packs a count stands for. */
export const openPacksUrl = (query: Record<string, string>) => packsUrl({ ...query, show: "todo" });
export const packUrl = (id: string) => `/ui/packs/${encodeURIComponent(id)}`;
/** A pack on the page where a person decides what to do with it. */
export const decisionUrl = (id: string) => `/ui/decisions?item=${encodeURIComponent(id)}`;
export const findingUrl = (id: number | string) => `/ui/findings/${encodeURIComponent(id)}`;
/** The findings list's `pack_status` for every finding but the wontfix ones: what the trend counts. */
export const NOT_WONTFIX = "in_progress,claimed,unverified,open,resolved,obsolete,none";
export const findingsUrl = (query: Record<string, string>) => `/ui/findings?${new URLSearchParams(query)}`;

export { DYNAMIC, STATIC };
