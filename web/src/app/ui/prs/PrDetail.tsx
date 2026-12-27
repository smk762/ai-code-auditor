"use client";
import { useSearchParams } from "next/navigation";
import { AppLink, ExtLink } from "@/components/AppLink";
import { int, plural, when } from "@/lib/format";
import { prsUrlFromParams, repoUrl } from "@/lib/links";
import type { Pr } from "./prs";
import "./prs.css";

const KIND: Record<string, [string, string]> = {
  conflict: ["merge conflict", "critical"], ci_failing: ["CI failing", "critical"], dep_closed: ["parent closed", "critical"],
  wrong_base: ["wrong base", "warn"], behind: ["behind", "warn"], changes_requested: ["changes requested", "warn"],
  stacked: ["stacked", "wait"], depends_on: ["depends on", "wait"], review_required: ["needs review", ""],
  checks_pending: ["checks running", ""], draft: ["draft", ""],
};
export const Chip = ({ tone = "", children }: { tone?: string; children: React.ReactNode }) => <span className={`pr-chip ${tone}`}>{children}</span>;
export const P0 = () => <Chip tone="p0">P0</Chip>;
export const days = (d: number) => (d < 1 ? "today" : `${Math.round(d)} d`);

export function Why({ kinds }: { kinds: string[] }) {
  return <>{kinds.map((k, i) => { const [label, tone] = KIND[k] ?? [k, ""]; return <Chip key={`${k}:${i}`} tone={tone}>{label}</Chip>; })}</>;
}

/** Refs such as `forge#12`: one that is open here leads to its own entry, over the list as it is filtered now. */
export function Refs({ refs, open }: { refs: string[]; open: ReadonlySet<string> }) {
  const here = useSearchParams();
  return <>{refs.map((r, i) => <span key={`${r}:${i}`}>{i > 0 && ", "}{open.has(r) ? <AppLink href={prsUrlFromParams(new URLSearchParams(here), r)}>{r}</AppLink> : r}</span>)}</>;
}

export function PrDetail({ p, open }: { p: Pr; open: ReadonlySet<string> }) {
  return (
    <div className="pr-detail">
      <header className="page">
        <h1>{p.title}</h1>
        <div className="sub"><ExtLink href={p.url}>{p.ref} on GitHub</ExtLink> · <a href={repoUrl(p.repo)}>{p.repo}</a> · by {p.author || "unknown"}</div>
      </header>
      <section className="card">
        <div className="pr-chips">
          {p.p0 && <P0 />}<Chip>{p.state}</Chip>{p.release && <Chip>release</Chip>}<Why kinds={p.blockers.map((b) => b.kind)} />
        </div>
        <p className="next">Next: {p.next_action}</p>
        <dl>
          {!!p.blockers.length && (
            <><dt>Why</dt><dd><ul>{p.blockers.map((b, i) => <li key={`${b.kind}:${i}`}><ExtLink href={b.url}>{b.detail}</ExtLink></li>)}</ul></dd></>
          )}
          {!!p.failed_checks.length && (
            <><dt>Failed checks</dt><dd><ul>{p.failed_checks.map((c, i) => <li key={`${c.name}:${i}`}><ExtLink href={c.url}>{c.name}</ExtLink></li>)}</ul></dd></>
          )}
          {!!p.pending_checks && <><dt>Checks</dt><dd>{int(p.pending_checks)} still running</dd></>}
          {!!p.blocks.length && <><dt>Holds up</dt><dd><Refs refs={p.blocks} open={open} /></dd></>}
          {!!p.closes.length && <><dt>Closes</dt><dd>{p.closes.map((c) => `${c.slug.split("/").pop()}#${c.number}`).join(", ")}</dd></>}
          <dt>Branch</dt><dd><span className="mono">{p.head}</span> into <span className="mono">{p.base}</span></dd>
          {!!p.labels.length && <><dt>Labels</dt><dd>{p.labels.join(", ")}</dd></>}
          <dt>Opened</dt><dd>{when(p.created_at)} ({plural(Math.round(p.open_days), "day")} open)</dd>
          <dt>Last change</dt><dd>{when(p.updated_at)} ({days(p.idle_days)})</dd>
        </dl>
      </section>
    </div>
  );
}
