"use client";
import { useEffect, useRef } from "react";

export type Ask = { title: string; body: string; verb: string; lines: string[]; run: () => void };

/** Asks before a token is revoked or replaced, with the lines that do the same from a shell. */
export function Confirm({ ask, close }: { ask: Ask | null; close: () => void }) {
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { if (ask) dialog.current?.showModal(); }, [ask]);
  if (!ask) return null;
  const done = (run?: () => void) => { dialog.current?.close(); close(); run?.(); };
  return (
    <dialog ref={dialog} className="ui-auth agents-confirm" aria-labelledby="confirm-title" onCancel={(e) => { e.preventDefault(); done(); }}>
      <h2 id="confirm-title">{ask.title}</h2>
      <p>{ask.body}</p>
      <details className="commands"><summary>The same from a shell</summary>{ask.lines.map((l) => <p key={l}><code>{l}</code></p>)}</details>
      <div className="row">
        <button type="button" className="secondary" autoFocus onClick={() => done()}>Cancel</button>
        <button type="button" className="primary" onClick={() => done(ask.run)}>{ask.verb}</button>
      </div>
    </dialog>
  );
}
