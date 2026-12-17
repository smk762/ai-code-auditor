"use client";
// What the Work pages show of a pack: its status, and the side panel.
import { ExtLink } from "@/components/AppLink";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { Markdown } from "@/components/Markdown";
import { Severity, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { ago, int, words } from "@/lib/format";
import { findingsUrl, packUrl, safeUrl } from "@/lib/links";

export type PackRow = Json<"/audit/work/queue.json">["rows"][number];

const TONE: Record<string, string> = { claimed: "warn", in_progress: "warn", unverified: "warn", resolved: "ok", wontfix: "muted", obsolete: "muted" };

export const PackStatus = ({ value }: { value: string }) => <span className={`status ${TONE[value] ?? ""}`}>{words(value) || "—"}</span>;

/** A hand-off takes only open or unverified work packs (never world-model reference packs). */
export const canHandOver = (status: string, kind = "") => (status === "open" || status === "unverified") && kind !== "world_model";

/** A pack id's spelling of its repo, as agent_pack.pack_id makes it: lower case, other runs one "-", 32 at most. */
export const packSlug = (repo: string) => repo.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 32);
export const PrLink = ({ url }: { url: string }) => (safeUrl(url) ? <> <ExtLink href={url}>PR</ExtLink></> : null);

export const place = (p: { path: string; line: number }) => `${p.path}${p.line ? `:${p.line}` : ""}`;

/** One pack beside a list: what it is, where it stands, its brief, and a hand-off of it alone. */
export function PackPanel({ id }: { id: string }) {
  const { data, error } = useApi("/audit/work/pack.json", { query: { id } });
  const { state, handOff, close } = useHandoff();
  if (!data) return <Waiting error={error} />;
  const p = data.pack;
  return (
    <div className="work-page">
      <header className="page"><h1>{p.title}</h1><div className="sub mono">{p.id}</div></header>
      <StaleNote error={error} />
      <dl className="facts">
        <dt>Status</dt><dd><PackStatus value={p.status} /><PrLink url={p.draft_pr_url} />{p.group === "duplicate" && <span className="muted"> (a duplicate)</span>}{p.status_updated_at && <span className="muted"> · {ago(p.status_updated_at)}</span>}</dd>
        <dt>Severity</dt><dd>{p.severity ? <Severity value={p.severity} /> : "—"}</dd>
        <dt>Kind</dt><dd>{p.kind_label}</dd>
        {p.finding_class && <><dt>Class</dt><dd>{words(p.finding_class)}{p.class_parent && <> · <a href={packUrl(p.class_parent)}>its class pack</a></>}</dd></>}
        {p.path && <><dt>Location</dt><dd className="mono">{place(p)}</dd></>}
        <dt>Repo</dt><dd>{p.repo} · <a href={findingsUrl({ repo: p.repo })}>findings</a> · <a href={`/ui/wiki/${encodeURIComponent(p.repo)}`}>wiki</a></dd>
      </dl>
      {canHandOver(p.status) && !state.open && (
        <button type="button" className="primary" onClick={() => void handOff([p.id], p.repo)}>Hand this pack to an agent</button>
      )}
      <HandoffBox state={state} close={close} />
      {data.brief_html ? <Markdown html={data.brief_html} /> : <p className="hint">This pack&apos;s file is gone, so there is no brief to show.</p>}
    </div>
  );
}

/** `perRepo`: the selection may span repos, and the hand-off takes the most severe of each. */
export const handoffLimit = (n: number, max: number, perRepo = false) =>
  `${int(n)} selected: the ${max} most severe${perRepo ? " of each repo" : ""} are handed over, since agents stall on long lists.`;
