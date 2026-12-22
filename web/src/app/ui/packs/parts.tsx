"use client";
// Small pieces the packs and the findings pages both show.
import { AppLink, ExtLink } from "@/components/AppLink";
import type { Json } from "@/lib/api";
import { ago, words } from "@/lib/format";
import type { Term } from "@/lib/glossary";
import { wikiUrl } from "@/lib/links";

type Detail = Json<"/audit/packs/{pack_id}/detail.json">;

export const STATUSES = ["open", "claimed", "in_progress", "unverified", "resolved", "wontfix", "obsolete"] as const;
export type Status = (typeof STATUSES)[number];
/** Work still to do. */
export const ACTIVE: readonly string[] = ["open", "claimed", "in_progress", "unverified"];

const TONE: Record<string, string> = { claimed: "warn", in_progress: "warn", unverified: "warn", resolved: "ok", wontfix: "muted", obsolete: "muted" };
/** A pack's status in words, toned by where it stands. The one definition: the Work pages and the findings pages use it. */
export const PackStatus = ({ value }: { value: string }) => <span className={`status ${TONE[value] ?? ""}`.trim()}>{words(value) || "—"}</span>;
/** The glossary term that says what a status means. */
export const STATUS_TERM: Record<Status, Term> = {
  open: "todo", claimed: "claimed", in_progress: "in_flight", unverified: "unverified", resolved: "resolved", wontfix: "wontfix", obsolete: "obsolete",
};

/** The PRs a pack was worked in: its draft, and the merged ones that name it. */
export function PackPrs({ draft, merged }: { draft: string; merged: Detail["merged_prs"] }) {
  if (!draft && !merged.length) return <span className="muted">none known</span>;
  return (
    <ul className="plain">
      {draft && !merged.some((p) => p.url === draft) && <li><ExtLink href={draft}>Draft PR</ExtLink></li>}
      {merged.map((p) => (
        <li key={p.url}><ExtLink href={p.url}>{p.repo} #{p.number}</ExtLink> {p.title} <span className="muted" title={p.merged_at}>· merged {ago(p.merged_at)}</span></li>
      ))}
    </ul>
  );
}

/** The wiki pages that cite a file, or the repo's first page when none does. */
export function WikiLinks({ repo, pages }: { repo: string; pages: Detail["wiki"] }) {
  if (!pages.length) return <span className="muted">no wiki for this repo</span>;
  return (
    <>
      {pages.map((p, i) => <span key={p.slug}>{i > 0 && " · "}<AppLink href={wikiUrl(repo, p.slug)}>{p.title}</AppLink></span>)}
      {!pages[0]?.cites && <span className="muted"> (no page cites this file)</span>}
    </>
  );
}
