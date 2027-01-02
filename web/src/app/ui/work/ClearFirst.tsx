"use client";
import { ExtLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { CopyLine } from "@/components/Handoff";
import { InfoTip } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int } from "@/lib/format";

type Pr = Json<"/audit/work/clear-first">["prs"][number];
const PRS: Column<Pr>[] = [
  { key: "number", label: "PR", num: true, render: (p) => <ExtLink href={p.url}>#{p.number}</ExtLink> },
  { key: "what", label: "Needs", className: "title", info: "What an agent does to move the pull request on." },
  { key: "author", label: "Opened by", info: "Only the agent that opened a pull request fixes its checks and conflicts. Any listed model may review it.", render: (p) => <span className="mono">{p.author}</span> },
  { key: "days", label: "Days open", num: true },
];

/** A repo with too many open PRs that agents can finish: which to clear before a new pack, and the line that hands them
 *  over. The server decides; nothing shows below the limit, or when the count isn't known. */
export function ClearFirst({ repo, named, onNamed }: { repo: string; named: boolean; onNamed: (on: boolean) => void }) {
  const { data } = useApi("/audit/work/clear-first", { query: { repo } });
  if (!data?.over) return null;
  return (
    <section className="clear-first" aria-label="Open pull requests to clear first">
      <p><b>Clear open pull requests first.</b> Agents can finish {int(data.count ?? 0)} here, and the limit is {int(data.limit)}, so they take no new pack below high.<InfoTip term="open_pr_cap" label="About the limit on open pull requests" /></p>
      <CopyLine text={data.instruction} label="Clear-first instruction" />
      <details className="tbl"><summary>The pull requests, oldest first</summary>
        <DataTable label="Pull requests to clear first" columns={PRS} rows={data.prs} keyOf={(p) => String(p.number)} />
        {!!data.more && <p className="muted">And {int(data.more)} more.</p>}
      </details>
      <label><input type="checkbox" checked={named} onChange={(e) => onNamed(e.target.checked)} /> Hand over packs anyway: I picked these, they come first</label>
    </section>
  );
}
