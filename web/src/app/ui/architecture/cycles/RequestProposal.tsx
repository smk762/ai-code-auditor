"use client";
// Asking an agent to work out how to break a cycle. Nothing runs from here: the button copies a line that fetches the
// instruction from GET /audit/cycles/{id}/handoff, and the agent posts its proposal with its own token.
import { useRef, useState } from "react";
import { CopyLine } from "@/components/Handoff";
import { get, type Json } from "@/lib/api";
import { copyLater } from "@/lib/clipboard";

type Cycle = Json<"/audit/cycles/{cycle_id}/proposal">;
type Asked = { busy: boolean; error: string; copied: boolean; got: Json<"/audit/cycles/{cycle_id}/handoff"> | null };
const NONE: Asked = { busy: false, error: "", copied: false, got: null };

export function RequestProposal({ c }: { c: Cycle }) {
  const [agent, setAgent] = useState(c.agents[0]?.id ?? "");
  const [asked, setAsked] = useState<Asked>(NONE);
  const turn = useRef(0); // picking another agent makes an answer still on its way stale
  const name = c.agents.find((a) => a.id === agent)?.name ?? agent;
  const fresh = c.proposal && !c.proposal.stale;

  const request = async () => {
    const mine = ++turn.current;
    const job = get("/audit/cycles/{cycle_id}/handoff", { path: { cycle_id: c.id }, query: { agent } }) as Promise<NonNullable<Asked["got"]>>;
    const copying = copyLater(job.then((h) => h.instruction));
    setAsked({ ...NONE, busy: true });
    try {
      const got = await job;
      const copied = await copying;
      if (turn.current === mine) setAsked({ ...NONE, copied, got });
    } catch (e) {
      if (turn.current === mine) setAsked({ ...NONE, error: e instanceof Error ? e.message : String(e) });
    }
  };

  return (
    <section className="card" aria-label="Request a proposed fix">
      <h2>{fresh ? "Ask for another proposal" : "Ask an agent for a fix"}</h2>
      <p className="hint">
        The agent reads the code and proposes what to move; it changes nothing. This copies a line to paste into it, opened in {c.repo}.
        {fresh && " Its proposal replaces the one above."}
      </p>
      <div className="row">
        <label>Investigating agent <select value={agent} onChange={(e) => { turn.current++; setAsked(NONE); setAgent(e.target.value); }}>
          {c.agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
        </select></label>
        <button type="button" className="secondary" disabled={asked.busy || !agent} onClick={() => void request()}>Request proposed fix</button>
      </div>
      {asked.error && <p className="err" role="alert">Could not fetch the instruction: {asked.error}</p>}
      {asked.got && (
        <>
          <p className="hint" role="status">
            {asked.copied ? "Copied." : "Not copied yet: press Copy."} Paste it into {name}. Reload this page once the agent says it has posted its proposal.
          </p>
          <CopyLine key={asked.got.url} text={asked.got.instruction} label="Agent instruction" />
          <div className="handoff"><details><summary>What the agent will read</summary><textarea readOnly rows={14} value={asked.got.prompt} aria-label="Full instructions" /></details></div>
        </>
      )}
    </section>
  );
}
