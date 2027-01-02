"use client";
import { type FormEvent, useRef, useState } from "react";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { Badge, InfoTip, StaleNote, Waiting } from "@/components/ui";
import { ViewData } from "@/components/ViewData";
import type { Column } from "@/lib/table";
import { get, type Json, send, useApi } from "@/lib/api";
import { int, plural, when } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { CycleGraph } from "./CycleGraph";
import { RequestProposal } from "./RequestProposal";
import { AUTH_HINT, canHandOff, isThere, leaveFieldFirst, PackLink, RepoLink, Said, useSave } from "../parts";

type Cycle = Json<"/audit/cycles/{cycle_id}/proposal">;
type Proposal = NonNullable<Cycle["proposal"]>;
type Given = { status: "approved" | "dismissed"; note: string };

/** Why a decided cycle has no imports to show, or "". */
export const seen = (reported: boolean | null) => (reported ? "" : reported === null ? "repo not read whole" : "not in the latest scan");

/** One cycle: the imports that make it, an agent's proposal if there is one, and the decision. */
export function CycleDetail({ id, onChanged, next }: { id: string; onChanged?: () => void; next?: (() => void) | undefined }) {
  const { data: c, error, reload } = useApi("/audit/cycles/{cycle_id}/proposal", { path: { cycle_id: id } }, { skip: !id });
  const [editing, setEditing] = useState(false);
  const [gone, setGone] = useState(false);
  const { busy, error: failed, said, save, refuse } = useSave();
  const handoff = useHandoff();
  if (!c) return <Waiting error={error} />;
  const d = c.decision;

  const changed = async (ok: boolean) => {
    if (!ok) return;
    setEditing(false);
    handoff.close();
    onChanged?.();
  };
  const decide = async ({ status, note: typed }: Given) => {
    // the agent's untouched proposal is not a reason to dismiss
    const note = status === "dismissed" && typed === c.proposal?.note ? "" : typed;
    if (status === "approved" && note.length < c.note_min) { refuse(`Say what to move (${int(c.note_min)} characters or more).`); return; }
    await changed(await save("Not saved", async () => {
      const out = await send("post", "/audit/cycles/{cycle_id}/decision", { path: { cycle_id: id } }, { status, note });
      await reload(); // before the buttons work again, so a second click can't decide on what was there before
      // Branch on the decision that was saved. A pack is optional: an approval with none is still an approval.
      if (status === "approved") {
        return out.pack_id
          ? <>Approved: pack <a href={packUrl(out.pack_id)}>{out.pack_id}</a> is {out.status}</>
          : <>Approved {id}</>;
      }
      return <>Dismissed {id}</>;
    }));
  };
  const withdraw = async () => changed(await save("Not changed", async () => {
    await send("delete", "/audit/cycles/{cycle_id}/decision", { path: { cycle_id: id } });
    // Only its decision kept one the latest scan doesn't report, and one that changed since has another id: then there is nothing left to show.
    if (!await isThere(get("/audit/cycles/{cycle_id}/proposal", { path: { cycle_id: id } }))) { setGone(true); return <>{id} is withdrawn: the latest scan has no cycle by that id</>; }
    await reload();
    return <>{id} is a proposal again</>;
  }));

  if (gone) return <div className="arch-detail"><Said error={failed} said={said} next={next} /></div>;
  return (
    <div className="arch-detail">
      <header className="page">
        <h1>{plural(c.members.length, "module")} in a circle</h1>
        <div className="sub"><RepoLink name={c.repo} /> · <span className="mono">{c.id}</span></div>
        {seen(c.reported) && <Badge>{seen(c.reported)}</Badge>}
      </header>
      <StaleNote error={error} />
      <Said error={failed} said={said} next={next} />
      {c.was && <p className="hint">Still or again a cycle after {c.was} was resolved: needs a fresh approval.</p>}
      <Imports c={c} />
      {d && !editing && (
        <section className="card">
          <h2>{d.status === "approved" ? "Approved" : "Dismissed"} {when(d.decided_at)}</h2>
          <dl className="facts">
            {d.note && <><dt>{d.status === "approved" ? "What to move" : "Note"}</dt><dd>{d.note}</dd></>}
            {c.pack && <><dt>Work</dt><dd><PackLink pack={c.pack} /></dd></>}
          </dl>
          <div className="row">
            {d.status === "approved" ? (
              <>
                {c.pack && canHandOff(c.pack) && (
                  <button type="button" className="primary" disabled={handoff.state.busy}
                    onClick={() => void handoff.handOff([c.pack?.id ?? ""], c.repo)}>Copy agent instruction</button>
                )}
                <button type="button" className="secondary" disabled={busy} onClick={() => setEditing(true)}>Edit</button>
                <button type="button" className="secondary" disabled={busy} onClick={() => void withdraw()}>Withdraw</button>
              </>
            ) : <button type="button" className="secondary" disabled={busy} title="Make it a proposal again" onClick={() => void withdraw()}>Restore</button>}
          </div>
          <HandoffBox state={handoff.state} close={handoff.close} />
        </section>
      )}
      {(!d || editing) && (
        <>
          <ProposalCard p={c.proposal} />
          {c.reported && <RequestProposal key={c.id} c={c} />}
          <DecisionForm key={`${d?.decided_at ?? ""}:${c.proposal?.at ?? ""}`} c={c} busy={busy} decide={decide} cancel={editing ? () => setEditing(false) : undefined} />
        </>
      )}
    </div>
  );
}

type Import = Cycle["edges"][number];
const edgeKey = (e: { from: string; to: string }) => `${e.from}>${e.to}`;

/** The cycle's imports: drawn, listed with where each is written, and behind "View data" for a download. */
function Imports({ c }: { c: Cycle }) {
  const cut = new Set(c.cuts.map(edgeKey));
  if (!c.edges.length) {
    return (
      <section className="card">
        <h2>Modules</h2>
        <ul className="plain mono">{c.members.map((m) => <li key={m}>{m}</li>)}</ul>
      </section>
    );
  }
  const columns: Column<Import>[] = [
    { key: "from", label: "Importing module" },
    { key: "to", label: "Imported module" },
    { key: "site", label: "Written at", value: (e) => e.sites.join(" ") },
    { key: "names", label: "Names", value: (e) => e.names.join(" "), wide: true },
    { key: "lazy", label: "Inside a function", term: "lazy_import" },
    { key: "implicit", label: "Implicit", term: "implicit_import" },
    { key: "cut", label: "In the fewest cuts", term: "fewest_cuts", value: (e) => cut.has(edgeKey(e)) },
  ];
  return (
    <section className="card">
      <div className="card-head"><h2>Imports in the cycle</h2><InfoTip term="module_cycle" /></div>
      <CycleGraph members={c.members} edges={c.edges} cuts={c.cuts} />
      <ul className="plain mono imports">
        {c.edges.map((e) => (
          <li key={edgeKey(e)}>
            <span>{e.sites[0] ?? e.from} → {e.to}</span>
            <span className="muted">({e.names.join(", ")})</span>
            {e.lazy && <Badge>inside a function</Badge>}
            {e.implicit && <Badge title="Python runs the package first">implicit</Badge>}
            {cut.has(edgeKey(e)) && <Badge>fewest cuts</Badge>}
          </li>
        ))}
      </ul>
      <div className="card-foot">
        {c.cuts.length > 0 && <p className="hint">The fewest cuts are a hint: they count imports and can&apos;t see the real dependency.</p>}
        <ViewData id="imports" title={`Imports in ${c.id}`} columns={columns} rows={c.edges} keyOf={edgeKey} note={c.repo} />
      </div>
    </section>
  );
}

function lead(p: Proposal): string {
  if (p.verdict === "leave") return "suggests leaving this cycle alone.";
  if (p.offered) return "proposed the note below: read it against the imports, then approve or edit it.";
  return `proposed a fix with ${p.confidence} confidence, so it isn't filled in.`;
}

function ProposalCard({ p }: { p: Cycle["proposal"] }) {
  if (!p) return <p className="hint">No agent has proposed a fix for this cycle. The hint isn&apos;t one.</p>;
  if (p.stale) return <p className="hint">An agent&apos;s proposal is out of date: the cycle&apos;s imports changed since it was written.</p>;
  const pairs = (list: Proposal["add"]) => (list.length ? list.map((e) => <div key={`${e.from}>${e.to}`}>{e.from} → {e.to}</div>) : "none");
  return (
    <section className="card">
      <div className="card-head"><h2>Agent proposal · {p.author}</h2><InfoTip term="cycle_proposal" /></div>
      <p>{p.author} {lead(p)}</p>
      <dl className="facts">
        {!p.offered && <><dt>Proposed note</dt><dd>{p.note}</dd></>}
        {p.why && <><dt>Why</dt><dd>{p.why}</dd></>}
        {p.verdict === "fix" && (
          <><dt>Removes</dt><dd className="mono">{pairs(p.remove)}</dd><dt>Adds</dt><dd className="mono">{pairs(p.add)}</dd></>
        )}
      </dl>
    </section>
  );
}

function DecisionForm({ c, busy, decide, cancel }: { c: Cycle; busy: boolean; decide: (g: Given) => Promise<void>; cancel?: (() => void) | undefined }) {
  const note = useRef<HTMLTextAreaElement>(null);
  const { decision: d, proposal: p } = c;
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const by = (e.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
    void decide({ status: by?.value === "dismissed" || !c.reported ? "dismissed" : "approved", note: note.current?.value.trim() ?? "" });
  };
  // The box is filled by itself only for a fresh high-confidence fix; below that a person chooses to start from it.
  const take = () => { if (note.current && p) { note.current.value = p.note; note.current.focus(); } };
  return (
    <form className="card" onSubmit={submit} onKeyDown={leaveFieldFirst} aria-label="Decision">
      <label className="field">What to move
        <textarea ref={note} name="note" rows={5} minLength={c.note_min} defaultValue={d?.note || (p?.offered && !p.stale ? p.note : "")}
          placeholder="Needed to approve: which names belong in which module, and which import is the real dependency" />
      </label>
      <div className="row">
        {c.reported && <button className="primary" value="approved" disabled={busy}>{d ? "Update approval" : "Approve"}</button>}
        <button className="secondary" value="dismissed" formNoValidate disabled={busy}>Dismiss</button>
        {cancel && <button type="button" className="secondary" disabled={busy} onClick={cancel}>Cancel</button>}
        <span className="muted">{busy ? "Saving…" : AUTH_HINT}</span>
        {p && (
          <span className="agent-pick">
            <span className={`conf conf-${p.stale ? "stale" : p.confidence}`} title={p.author}>
              Agent suggestion · {p.stale ? "out of date" : p.verdict === "leave" ? "suggests leaving it" : `${p.confidence} confidence`}
            </span>
            {!p.stale && p.verdict === "fix" && p.note && <button type="button" className="secondary" disabled={busy} onClick={take}>Use agent&apos;s suggestion</button>}
          </span>
        )}
      </div>
    </form>
  );
}
