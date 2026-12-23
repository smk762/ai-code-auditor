"use client";
import { type FormEvent, useId, useState } from "react";
import { HandoffBox, useHandoff } from "@/components/Handoff";
import { Meter } from "@/components/marks";
import { Badge, InfoTip, StaleNote, Waiting } from "@/components/ui";
import { get, type Json, send, useApi } from "@/lib/api";
import { int, plural, when } from "@/lib/format";
import { packUrl } from "@/lib/links";
import { AUTH_HINT, canHandOff, isThere, leaveFieldFirst, PackLink, RepoLink, Said, useSave } from "../parts";

type Detail = Json<"/audit/extraction/{candidate_id}">;
type Candidate = Detail["candidate"];
type Given = { status: "approved" | "dismissed"; units: string[]; target_repo: string; target_module: string; note: string };

/** What the risk number is made of. */
export const riskNote = (c: Pick<Candidate, "copy_risk" | "score">) => (c.copy_risk
  ? `${int(c.copy_risk.copies)} non-test ${c.copy_risk.copies === 1 ? "copy" : "copies"} · churn ${c.copy_risk.churn.toFixed(2)} · ${plural(c.copy_risk.agent_prs, "agent PR")} touched them in 90 days · similarity ${c.score?.toFixed(2) ?? "—"}`
  : "similarity score; copy risk comes with the next ecosystem run");

/** The three served parts of a copy risk, in words. How they are weighed into the score is the server's. */
export const riskParts = (r: NonNullable<Candidate["copy_risk"]>) =>
  `${int(r.copies)} ${r.copies === 1 ? "copy" : "copies"} · churn ${r.churn.toFixed(2)} · ${plural(r.agent_prs, "agent PR")}`;

/** A small count as one square each, so three copies look like three. Past a dozen it is the number alone. */
const Pips = ({ n }: { n: number }) => (n > 0 && n <= 12 ? <span className="arch-pips" aria-hidden="true">{Array.from({ length: n }, (_, i) => <i key={i} />)}</span> : null);

const STATE = { left: "still there", gone: "gone", unknown: "could not be read" };

/** One candidate: what is duplicated, the decision on it, and the form to make or change that decision. */
export function CandidateDetail({ id, onChanged, next }: { id: string; onChanged?: () => void; next?: (() => void) | undefined }) {
  const { data, error, reload } = useApi("/audit/extraction/{candidate_id}", { path: { candidate_id: id } }, { skip: !id });
  const [editingFor, setEditingFor] = useState<string | null>(null);
  const [goneFor, setGoneFor] = useState<string | null>(null);
  const editing = editingFor === id;
  const gone = goneFor === id;
  const setEditing = (on: boolean) => setEditingFor(on ? id : null);
  const setGone = (on: boolean) => setGoneFor(on ? id : null);
  const { busy, error: failed, said, save, refuse } = useSave();
  const handoff = useHandoff();
  if (!data) return <Waiting error={error} />;
  const c = data.candidate;
  const d = c.decision;

  const changed = async (ok: boolean) => {
    if (!ok) return;
    setEditing(false);
    handoff.close();
    onChanged?.();
  };
  const decide = async (given: Given) => {
    if (given.status === "approved" && !given.units.length) { refuse("Tick at least one copy to replace."); return; }
    await changed(await save("Not saved", async () => {
      const out = await send("post", "/audit/extraction/{candidate_id}/decision", { path: { candidate_id: id } }, given);
      await reload(); // before the buttons work again, so a second click can't decide on what was there before
      return given.status === "approved" && out.pack_id
        ? <>Approved: pack <a href={packUrl(out.pack_id)}>{out.pack_id}</a> is {out.status}, {int(out.left)} of {int(out.copies)} copies left</>
        : <>Dismissed {id}</>;
    }));
  };
  const withdraw = async () => changed(await save("Not changed", async () => {
    await send("delete", "/audit/extraction/{candidate_id}/decision", { path: { candidate_id: id } });
    // Only its decision kept one the latest run doesn't report: then there is nothing left to show.
    if (!await isThere(get("/audit/extraction/{candidate_id}", { path: { candidate_id: id } }))) { setGone(true); return <>{id} is withdrawn: the latest run has no candidate by that id</>; }
    await reload();
    return <>{id} is a proposal again</>;
  }));

  if (gone) return <div className="arch-detail"><Said error={failed} said={said} next={next} /></div>;
  return (
    <div className="arch-detail">
      <header className="page">
        <h1>{c.title}</h1>
        <div className="sub mono">{[c.id, c.priority, c.domain].filter(Boolean).join(" · ")}</div>
        {!c.reported && <Badge>not in the latest run</Badge>}
      </header>
      <StaleNote error={error} />
      <Said error={failed} said={said} next={next} />
      {d && !editing && (
        <section className="card">
          <h2>{d.status === "approved" ? "Approved" : "Dismissed"} {when(d.decided_at || null)}</h2>
          <dl className="facts">
            {d.target_repo && <><dt>Shared code goes in</dt><dd className="mono">{d.target_module || d.target_repo}</dd></>}
            {d.note && <><dt>Note</dt><dd>{d.note}</dd></>}
            {c.pack && <><dt>Work</dt><dd><PackLink pack={c.pack} />{c.left !== null && <> · <Meter value={c.copies - c.left} of={c.copies} tone={c.left ? undefined : "ok"} label={`${int(c.copies - c.left)} of ${int(c.copies)} copies replaced`} /> <b>{int(c.left)}</b> of {int(c.copies)} copies left</>}</dd></>}
          </dl>
          <div className="row">
            {d.status === "approved" ? (
              <>
                {c.pack && canHandOff(c.pack) && (
                  <button type="button" className="primary" disabled={handoff.state.busy}
                    onClick={() => void handoff.handOff([c.pack?.id ?? ""], d.target_repo)}>Copy agent instruction</button>
                )}
                <button type="button" className="secondary" disabled={busy} onClick={() => setEditing(true)}>Edit</button>
                <button type="button" className="secondary" disabled={busy} onClick={() => void withdraw()}>Withdraw</button>
              </>
            ) : <button type="button" className="secondary" disabled={busy} title="Make it a proposal again" onClick={() => void withdraw()}>Restore</button>}
          </div>
          <HandoffBox state={handoff.state} close={handoff.close} />
        </section>
      )}
      {(!d || editing) && <DecisionForm key={d?.decided_at ?? ""} data={data} busy={busy} decide={decide} cancel={editing ? () => setEditing(false) : undefined} />}
      {d && !editing && (
        <section className="card">
          <h2>Copies</h2>
          <ul className="plain">
            {c.units.map((u) => <li key={u.key}><Where unit={u} />{u.state ? <Badge>{STATE[u.state]}</Badge> : d.status === "approved" && <span className="muted"> · not part of this work</span>}</li>)}
          </ul>
        </section>
      )}
      <section className="card">
        <h2>Why it was proposed</h2>
        <dl className="facts">
          {c.copy_risk ? (
            <>
              <dt>Copy risk<InfoTip term="copy_risk" /></dt>
              <dd><span className="arch-risk"><b>{c.copy_risk.score.toFixed(2)}</b><Meter value={c.copy_risk.score} of={1} label={`Copy risk ${c.copy_risk.score.toFixed(2)} of 1`} /></span></dd>
              <dt>Copies outside tests<InfoTip label="About copies outside tests">Copies in code an agent would find and imitate. Copies in tests, scripts and demos are not counted.</InfoTip></dt>
              <dd><Pips n={c.copy_risk.copies} />{int(c.copy_risk.copies)}</dd>
              <dt>Churn<InfoTip label="About churn">How much the files holding the copies changed lately, as the ecosystem run scored it. Code that changes often is edited, and copied, more.</InfoTip></dt>
              <dd>{c.copy_risk.churn.toFixed(2)}</dd>
              <dt>Agent PRs<InfoTip label="About agent PRs">Agent pull requests that changed a file holding a copy lately: agents are working right there.</InfoTip></dt>
              <dd><Pips n={c.copy_risk.agent_prs} />{int(c.copy_risk.agent_prs)}</dd>
              <dt>Similarity<InfoTip label="About similarity">How alike the copies are, as the run scored them. They are similar, not identical: read them all before approving.</InfoTip></dt>
              <dd>{c.score?.toFixed(2) ?? "—"}</dd>
            </>
          ) : (
            <>
              <dt>Similarity</dt>
              <dd><b>{c.score?.toFixed(2) ?? "—"}</b> <span className="muted">{riskNote(c)}</span></dd>
            </>
          )}
          <dt>Repos</dt><dd>{c.repos.map((r, i) => <span key={r}>{i > 0 && ", "}<RepoLink name={r} /></span>)}</dd>
          {c.rationale.length > 0 && <><dt>Seen</dt><dd><ul className="notes">{c.rationale.map((t) => <li key={t}>{t}</li>)}</ul></dd></>}
          {c.risks.length > 0 && <><dt>Risks</dt><dd><ul className="notes">{c.risks.map((t) => <li key={t}>{t}</li>)}</ul></dd></>}
        </dl>
      </section>
    </div>
  );
}

const Where = ({ unit: u }: { unit: Candidate["units"][number] }) =>
  <span><span className="mono">{u.repo}/{u.path}</span> <span className="muted">:: {u.symbol}</span> </span>;

function DecisionForm({ data, busy, decide, cancel }: { data: Detail; busy: boolean; decide: (g: Given) => Promise<void>; cancel?: (() => void) | undefined }) {
  const { candidate: c, repos, default_target: target } = data;
  const d = c.decision;
  const list = useId();
  const submit = (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const by = (e.nativeEvent as SubmitEvent).submitter as HTMLButtonElement | null;
    const f = new FormData(e.currentTarget);
    const text = (k: string) => String(f.get(k) ?? "").trim();
    void decide({
      status: by?.value === "dismissed" ? "dismissed" : "approved", units: f.getAll("unit").map(String),
      target_repo: text("target_repo"), target_module: text("target_module"), note: text("note"),
    });
  };
  return (
    <form className="card" onSubmit={submit} onKeyDown={leaveFieldFirst} aria-label="Decision">
      <fieldset>
        <legend>Copies to replace</legend>
        <p className="hint">Unticked by default: tests, scripts and demos. A helper there is a poor reason to take a dependency.</p>
        {c.units.filter((u) => u.chosen || !u.state).map((u) => ( // a copy only its pack still tracks can't be chosen
          <label key={u.key} className="unit"><input type="checkbox" name="unit" value={u.key} defaultChecked={d ? u.chosen : u.suggested} /><Where unit={u} /></label>
        ))}
      </fieldset>
      <div className="two">
        <label className="field">Shared code goes in<input type="text" name="target_repo" list={list} defaultValue={d?.target_repo || target} required /></label>
        <label className="field">Module (optional)<input type="text" name="target_module" className="mono" placeholder={`e.g. ${target.replace(/-/g, "_")}.hashing`} defaultValue={d?.target_module} /></label>
      </div>
      <datalist id={list}>{repos.map((r) => <option key={r} value={r} />)}</datalist>
      <label className="field">Note for the agent<textarea name="note" rows={3} placeholder="Optional: constraints, which copy is canonical, what to leave alone" defaultValue={d?.note} /></label>
      <div className="row">
        <button className="primary" value="approved" disabled={busy}>{d ? "Update approval" : "Approve"}</button>
        <button className="secondary" value="dismissed" formNoValidate disabled={busy}>Dismiss</button>
        {cancel && <button type="button" className="secondary" disabled={busy} onClick={cancel}>Cancel</button>}
        <span className="muted">{busy ? "Saving…" : `${AUTH_HINT} An agent's token is refused.`}</span>
      </div>
    </form>
  );
}
