"use client";
import { ExtLink } from "@/components/AppLink";
import { type Column, DataTable } from "@/components/DataTable";
import { Card, Empty, FoldCard, StaleNote, Waiting } from "@/components/ui";
import { type Json, useApi } from "@/lib/api";
import { int, plural } from "@/lib/format";
import { Chip, days } from "./PrDetail";

type List = Json<"/audit/prs/approvals.json">;
type Ready = List["ready"][number];
type Held = List["held"][number];

const pr = (p: Ready | Held) => <><ExtLink href={p.url}>{`${p.repo}#${p.number}`}</ExtLink> {p.title}</>;
const sized = (p: Ready) => p.additions + p.deletions;

/** Who reviewed the newest commit and what came of it, in words. */
function reviewed({ review: r }: Ready): string {
  if (!r.reviewer) return r.note || (r.state === "not_needed" ? "not needed" : "passed, no record of who");
  const found = r.findings == null ? "" : `, ${plural(r.findings, "finding")}${r.fixed ? `, ${int(r.fixed)} fixed` : ""}`;
  return `${r.reviewer}${r.same_agent ? " (the same agent as its author)" : ""}: ${r.outcome}${found}`;
}

const READY: Column<Ready>[] = [
  { key: "pr", label: "Pull request", className: "title", value: (p) => `${p.repo}#${p.number} ${p.title}`, render: (p) => <>{pr(p)}<div className="muted mono">{p.author}</div></> },
  { key: "size", label: "Size", num: true, value: sized, info: "Lines added and removed, and the files they are in.",
    render: (p) => <span className="nowrap">+{int(p.additions)} −{int(p.deletions)}<div className="muted">{plural(p.files, "file")}</div></span> },
  { key: "held", label: "Held for", className: "title", value: (p) => p.held_for.map((h) => h.label).join(" "), info: "The labels that say why it waits for a person, and what each means.",
    render: (p) => p.held_for.map((h) => <div key={h.label}><Chip>{h.label}</Chip> <span className="muted">{h.what}</span></div>) },
  { key: "review", label: "Reviewed by", className: "title", value: reviewed, info: "The pre-merge review of its newest commit: who did it and what came of it, or why none was needed." },
  { key: "days", label: "Age", num: true, info: "Days since it was opened.", render: (p) => days(p.days) },
  { key: "steps", label: "To land it", className: "title", value: (p) => [p.why, ...p.steps].filter(Boolean).join(" "), info: "What you do on GitHub, in this order. Nothing on this page approves anything.",
    render: (p) => <>{p.why && <div className="muted">{p.why}</div>}<ol className="steps">{p.steps.map((s) => <li key={s}>{s}</li>)}</ol></> },
];

const misses = (what: ReadonlyMap<string, string>) => (p: Held) => p.missing.map((k) => what.get(k) ?? k).join("; ") || p.why;
const waiting = (what: ReadonlyMap<string, string>, label: string): Column<Held>[] => [
  { key: "pr", label: "Pull request", className: "title", value: (p) => `${p.repo}#${p.number} ${p.title}`, render: pr },
  { key: "missing", label, className: "title", value: misses(what), info: "What it waits for, besides a person's word." },
  { key: "days", label: "Age", num: true, render: (p) => days(p.days) },
];

/** The held pull requests that miss only the owner's word, and what the others still miss. Reads only: an approval is a
 *  label the owner puts on, on GitHub. */
export function Approvals({ repo }: { repo: string }) {
  const { data: d, error } = useApi("/audit/prs/approvals.json", undefined, { poll: 300_000 });
  const mine = <T extends { repo: string }>(rows: readonly T[]) => rows.filter((r) => !repo || r.repo === repo);
  const ready = mine(d?.ready ?? []), held = mine(d?.held ?? []), unheld = mine(d?.unheld ?? []);
  const what = new Map<string, string>(d?.missing.map((m) => [m.key, m.what]));
  const counts = (d?.missing ?? []).map((m) => {
    const with_ = held.filter((p) => p.missing.includes(m.key));
    return { ...m, count: with_.length, only: with_.filter((p) => p.missing.length === 1).length };
  }).filter((m) => m.count);
  return (
    <>
      <Card title={`Ready for you to approve${d ? ` (${int(ready.length)})` : ""}`} hint="Held pull requests with nothing else missing: checks green, reviewed where a review is needed, proof in place, no conflict.">
        {!d ? <Waiting error={error} /> : (
          <>
            <StaleNote error={error} />
            {!!d.unread.length && <p className="err" role="alert">Not read: {d.unread.map((u) => `${u.repo} (${u.why})`).join("; ")}</p>}
            {!!counts.length && (
              <div className="misses">
                <p>The {int(held.length)} other held {held.length === 1 ? "one still misses" : "ones still miss"}:</p>
                <ul>{counts.map((m) => <li key={m.key}><b>{int(m.count)}</b> {m.what}{!!m.only && <span className="muted"> ({int(m.only)} nothing else)</span>}</li>)}</ul>
              </div>
            )}
            {!ready.length ? <Empty>None right now.</Empty> : (
              <>
                <DataTable label="Ready to approve" columns={READY} rows={ready} keyOf={(p) => `${p.repo}#${p.number}`} />
                {d.notes.map((n) => <p key={n} className="muted">{n}</p>)}
              </>
            )}
          </>
        )}
      </Card>
      {!!held.length && (
        <FoldCard panel="not-ready" title={`Held, not ready yet (${int(held.length)})`} hint="The nearest to ready first.">
          <DataTable label="Not ready yet" columns={waiting(what, "Still misses")} rows={held} keyOf={(p) => `${p.repo}#${p.number}`} />
        </FoldCard>
      )}
      {!!unheld.length && (
        <FoldCard panel="left-to-a-person" title={`No hold, but left to a person (${int(unheld.length)})`} hint="Nothing holds these, and no agent may finish them. A green one you agree with can be merged on GitHub.">
          <DataTable label="Left to a person" columns={waiting(what, "Why")} rows={unheld} keyOf={(p) => `${p.repo}#${p.number}`} />
        </FoldCard>
      )}
    </>
  );
}
