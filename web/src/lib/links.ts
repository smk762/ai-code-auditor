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

/** A GitHub URL from the API that must be an https URL with a github.com host. */
export function safeGitHubUrl(url: string | null | undefined): string | null {
  try {
    const u = new URL(String(url));
    return u.protocol === "https:" && (u.hostname === "github.com" || u.hostname.endsWith(".github.com")) ? u.href : null;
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
export const repoUrl = (name: string) => `/ui/repos/${encodeURIComponent(name)}`;
export const wikiUrl = (repo: string, page = "") => `/ui/wiki/${encodeURIComponent(repo)}${page ? `/${encodeURIComponent(page)}` : ""}`;
export const reportUrl = (name: string) => `/ui/reports/${encodeURIComponent(name)}`;
export const prsUrl = (query: Record<string, string> = {}) => { const q = new URLSearchParams(query).toString(); return q ? `/ui/prs?${q}` : "/ui/prs"; };
/** The Work list, filtered: it lists the work, never the world-model layer, unless `layer` says so. */
export const packsUrl = (query: Record<string, string>) => `/ui/work?${new URLSearchParams(query)}`;
/** The open packs a count stands for. */
export const openPacksUrl = (query: Record<string, string>) => packsUrl({ ...query, show: "todo" });
export const packUrl = (id: string) => `/ui/packs/${encodeURIComponent(id)}`;
export const findingUrl = (id: number | string) => `/ui/findings/${encodeURIComponent(id)}`;
/** The findings list's `pack_status` for every finding but the wontfix ones: what the trend counts. */
export const NOT_WONTFIX = "in_progress,claimed,unverified,open,resolved,obsolete,none";
export const findingsUrl = (query: Record<string, string>) => `/ui/findings?${new URLSearchParams(query)}`;

export { DYNAMIC, STATIC };
