"use client";
// Small pieces the packs and the findings pages both show.
import { AppLink, ExtLink } from "@/components/AppLink";
import type { Json } from "@/lib/api";
import { Badge, InfoTip } from "@/components/ui";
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

type Blocked = NonNullable<Detail["blocked"]>;
const TIP_CHARS = 320; // a tooltip is read at a glance; the pack's own page has the whole report

/** The badge of a pack no hand-off takes, and why: what the agent that stopped on it reported. */
export function BlockedBadge({ id, blocked: b }: { id: string; blocked: Blocked }) {
  const long = b.message.length > TIP_CHARS;
  return (
    <span className="nowrap"><Badge>blocked</Badge><InfoTip label={`Why ${id} is blocked`}>
      Blocked on another repo, as {b.agent || "an agent"} reported {ago(b.at)}: {long ? `${b.message.slice(0, TIP_CHARS).trimEnd()}… (open the pack for the rest)` : b.message}
    </InfoTip></span>
  );
}

const Ref = ({ to }: { to: Blocked["mentioned"][number] }) => <ExtLink href={to.url}>{to.kind && `${to.kind} `}{to.label}</ExtLink>;

/** Why a pack is blocked, in full, with the PR or issue that unblocks it. One the report only cites is shown as that:
 *  it may be the cause, or a part already merged. */
export function BlockedNote({ blocked: b }: { blocked: Blocked }) {
  return (
    <div className="blocked-note" role="note" aria-label="Blocked on another repo">
      <p><b>Blocked on another repo</b><InfoTip term="blocked_on_repo" label="About blocked packs" />{" "}
        <span className="muted">{b.agent && <span className="mono">{b.agent} · </span>}<span title={b.at}>{ago(b.at)}</span></span></p>
      <p>{b.message}</p>
      <p>{b.unblocked_by ? <><b>Unblocked by:</b> <Ref to={b.unblocked_by} /></> : <span className="muted">The report names no PR or issue that unblocks it{b.recheck_at && <>, so it is handed out again {b.recheck_at.slice(0, 10)}</>}.</span>}</p>
      {b.owner_repo && <p><b>Waits on:</b> <span className="mono">{b.owner_repo}</span></p>}
      {!!b.mentioned.length && <p><b>Mentioned in the report:</b> {b.mentioned.map((r, i) => <span key={r.url}>{i > 0 && ", "}<Ref to={r} /></span>)}</p>}
    </div>
  );
}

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
