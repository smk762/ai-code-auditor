// The search box's logic: what the menu offers, a hit's plain text and address, and the recent list.
import { isSitePath } from "./links";
import { GROUPS } from "./nav";

export type Row = { key: string; kind: string; title: string; note: string; url: string; severity?: string; status?: string };

/** The menu's pages that match, sub-pages included. Needs no request, so it is there with the API down. */
export function menuRows(q: string): Row[] {
  const words = q.toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length || words.some((w) => w.includes(":"))) return [];
  const rows: Row[] = [];
  for (const g of GROUPS) for (const i of g.items) {
    rows.push({ key: `page:${i.href}`, kind: "Pages", title: i.label, note: g.label, url: i.href });
    for (const c of i.children ?? []) if (c.href !== i.href) {
      rows.push({ key: `page:${c.href}`, kind: "Pages", title: `${i.label} › ${c.label}`, note: g.label, url: c.href });
    }
  }
  // a page named by the word comes before one that is only in the group of that name
  const rank = (r: Row) => (r.title.toLowerCase().startsWith(words.join(" ")) ? 0 : words.every((w) => r.title.toLowerCase().includes(w)) ? 1 : 2);
  return rows.filter((r) => words.every((w) => `${r.title} ${r.note}`.toLowerCase().includes(w)))
    .sort((a, b) => rank(a) - rank(b)).slice(0, 6);
}

/** Text out of the untrusted-data block the API wraps it in for agents (auditor/untrusted.py). */
export function unfence(text: string): string {
  const m = /^(`{3,})untrusted-repo-data\n([\s\S]*)\n\1$/.exec(text.trim());
  return (m?.[2] ?? text).trim();
}

/** A hit's address in this app, or "" when it isn't one of ours. */
export function hitPath(url: string): string {
  try {
    const u = new URL(url, "http://x");
    return u.pathname.startsWith("/ui/") ? u.pathname + u.search + u.hash : "";
  } catch {
    return "";
  }
}

export type Hit = { title?: string; url?: string | null; text?: string; tags?: string[] };

/** rag-chat's hits as rows grouped by kind, leaving out what is already listed. */
export function hitRows(hits: Hit[], shown: ReadonlySet<string>): Row[] {
  const rows: Row[] = [];
  for (const h of hits) {
    const url = hitPath(h.url ?? "");
    const tags = h.tags ?? [];
    if (!url || shown.has(url) || rows.some((r) => r.url === url)) continue;
    rows.push({
      key: `hit:${url}`, kind: tags.includes("kind:wiki") ? "Wiki, by meaning" : "Packs, by meaning",
      title: unfence(h.title ?? "") || url, note: tags.find((t) => t.startsWith("repo:"))?.slice(5) ?? "", url,
    });
  }
  return rows.sort((a, b) => a.kind.localeCompare(b.kind));
}

/** `text` with the part being typed replaced by `full` ("leak sev" + "severity:" → "leak severity:"). A finished
 *  filter gets a space after it, ready for the next word. */
export function completed(text: string, full: string): string {
  return text.replace(/\S*$/, "") + full + (full.endsWith(":") ? "" : " ");
}

/** The completions that still fit what is typed: those of the query before are shown until the next answer comes. */
export function fitting(text: string, fills: string[]): string[] {
  const last = (/\S*$/.exec(text)?.[0] ?? "").toLowerCase();
  const value = last.indexOf(":") + 1;
  return fills.filter((full) => {
    const f = full.toLowerCase();
    if (!value) return last.length > 1 && f.startsWith(last);
    return f !== last && f.startsWith(last.slice(0, value)) && f.includes(last.slice(value), value);
  });
}

/** What the meaning search is asked: the words with no filters, and the repo if one is named. A filter is a whole
 *  part, and the last of a kind counts, as in the jump's own parsing (auditor/ui_jump.py `parse`). */
export function meaningQuery(text: string): { words: string; repo: string } {
  const words: string[] = [];
  let repo = "";
  for (const part of text.split(/\s+/).filter(Boolean)) {
    const m = /^(repo|severity|status):(.*)$/i.exec(part);
    if (!m) words.push(part);
    else if (m[1]?.toLowerCase() === "repo" && m[2]) repo = m[2];
  }
  return { words: words.join(" "), repo };
}

export const RECENT_KEY = "ai-audit-recent";
const KEEP = 8;
type Recent = { title: string; note: string; url: string };

export function readRecent(raw: string): Recent[] {
  try {
    const list = JSON.parse(raw || "[]") as unknown;
    return (Array.isArray(list) ? list as Recent[] : [])
      .filter((r) => typeof r?.url === "string" && isSitePath(r.url) && typeof r.title === "string").slice(0, KEEP);
  } catch {
    return [];
  }
}
export const withRecent = (raw: string, r: Recent): string =>
  JSON.stringify([{ title: r.title, note: r.note, url: r.url }, ...readRecent(raw).filter((x) => x.url !== r.url)].slice(0, KEEP));
