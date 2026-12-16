"use client";
import { useEffect, useRef, useState } from "react";
import { type Ask, onAsk } from "@/lib/token-prompt";

/** The dialog that asks for the API token when an action is refused without one (src/lib/api.ts). */
export function TokenPrompt() {
  const [ask, setAsk] = useState<Ask | null>(null);
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { onAsk(setAsk); return () => onAsk(null); }, []);
  useEffect(() => { if (ask) dialog.current?.showModal(); }, [ask]);
  if (!ask) return null;
  const done = (value: string | null) => { dialog.current?.close(); setAsk(null); ask.done(value); };
  return (
    <dialog ref={dialog} className="ui-auth" aria-labelledby="auth-title" onCancel={(e) => { e.preventDefault(); done(null); }}>
      <form onSubmit={(e) => {
        e.preventDefault();
        done(String(new FormData(e.currentTarget).get("token") ?? "").trim() || null);
      }}>
        <h2 id="auth-title">Sign in for actions</h2>
        <p>{ask.message}</p>
        <input type="password" name="token" autoComplete="current-password" aria-label="API token or auth code" required autoFocus />
        <div className="row">
          <button type="button" className="secondary" onClick={() => done(null)}>Cancel</button>
          <button className="primary">Continue</button>
        </div>
        <p className="hint">Kept for this browser tab only.</p>
      </form>
    </dialog>
  );
}
