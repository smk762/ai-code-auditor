"use client";
// What the two grant pages share. Granting and revoking need a person's credential: send() asks for it, and the
// server refuses every agent token.
import { type FormEvent, type ReactNode, useEffect, useRef, useState } from "react";
import { copyFrom } from "@/lib/clipboard";
import { daysAhead } from "../fmt";

export type Write = { busy: boolean; said: { text: string; bad: boolean } | null; run: (failed: string, job: () => Promise<string>) => Promise<string> };

/** One write at a time. `job` gives the sentence to show once it has worked; a failure shows "<failed>: why", and is
 *  the answer too ("" when it worked). */
export function useWrite(): Write {
  const [busy, setBusy] = useState(false);
  const [said, setSaid] = useState<Write["said"]>(null);
  const going = useRef(false); // a second click can come before the button is drawn disabled
  const run = async (failed: string, job: () => Promise<string>) => {
    if (going.current) return "another request is still running";
    going.current = true;
    setBusy(true);
    setSaid(null);
    try {
      setSaid({ text: await job(), bad: false });
      return "";
    } catch (e) {
      const why = `${failed}: ${e instanceof Error ? e.message : String(e)}`;
      setSaid({ text: why, bad: true });
      return why;
    } finally {
      going.current = false;
      setBusy(false);
    }
  };
  return { busy, said, run };
}

export const Said = ({ of: w }: { of: Write }) =>
  <span role="status" className={w.said?.bad ? "err" : ""}>{w.busy ? "Sending…" : w.said?.text}</span>;

/** Asks why, and who: a revocation is recorded with both. */
export function RevokeDialog({ id, minReason, write, revoke, close }: {
  id: string; minReason: number; write: Write; revoke: (reason: string, by: string) => Promise<string>; close: () => void;
}) {
  const box = useRef<HTMLDialogElement>(null);
  const [failed, setFailed] = useState("");
  useEffect(() => { box.current?.showModal(); }, []);
  const submit = async (e: FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    const f = new FormData(e.currentTarget);
    const why = await write.run("Not revoked", () => revoke(String(f.get("reason")).trim(), String(f.get("by")).trim()));
    if (why) setFailed(why); else close();
  };
  return ( // onClose: the browser lets a page hold back one Esc, not a second
    <dialog ref={box} className="ui-auth" aria-labelledby="revoke-title" onCancel={(e) => { e.preventDefault(); if (!write.busy) close(); }} onClose={close}>
      <form onSubmit={submit}>
        <h2 id="revoke-title">Revoke {id}?</h2>
        <label>Why ({minReason}+ characters) <input type="text" name="reason" minLength={minReason} maxLength={1000} required autoFocus /></label>
        <label>Your name <input type="text" name="by" maxLength={80} required /></label>
        {failed && !write.busy && <p className="err" role="alert">{failed}</p>}
        <div className="row">
          <button type="button" className="secondary" disabled={write.busy} onClick={close}>Cancel</button>
          <button className="primary" disabled={write.busy}>Revoke</button>
        </div>
      </form>
    </dialog>
  );
}

/** A few fields and the line they make, to copy for an agent. Nothing is sent from here. */
export function LineForm({ button, label, line, children }: { button: string; label: string; line: string; children: ReactNode }) {
  const box = useRef<HTMLTextAreaElement>(null);
  const [done, setDone] = useState<{ of: string; ok: boolean } | null>(null);
  return (
    <form onSubmit={async (e) => { e.preventDefault(); if (box.current) setDone({ of: line, ok: await copyFrom(box.current) }); }}>
      <div className="fields">{children}</div>
      <div className="handoff">
        <textarea ref={box} readOnly rows={3} value={line} aria-label={label} />
        <div className="row">
          <button className="secondary">{button}</button>
          <span role="status">{done?.of === line ? (done.ok ? "Copied" : "Select the line and copy it") : ""}</span>
        </div>
      </div>
    </form>
  );
}

/** Form values, and the expiry they mean as of the last change: the line shown has to hold a real time. */
export function useGrantForm<V extends { days: string }>(start: V) {
  const [form, setForm] = useState(() => ({ v: start, at: Date.now() }));
  const set = (patch: Partial<V>) => setForm((f) => ({ v: { ...f.v, ...patch }, at: Date.now() }));
  const expires = (now: number) => daysAhead(form.v.days, now);
  return { v: form.v, set, shown: expires(form.at), expires };
}

type CommonFields = { days: string; reason: string; by: string };
export function CommonInputs({ v, set, maxDays, minReason }: { v: CommonFields; set: (p: Partial<CommonFields>) => void; maxDays: number; minReason: number }) {
  return (
    <>
      <label>Expires in (days) <input type="number" name="days" min={1} max={maxDays} required value={v.days} onChange={(e) => set({ days: e.target.value })} /></label>
      <label>Given by <input type="text" name="by" maxLength={80} required value={v.by} onChange={(e) => set({ by: e.target.value })} /></label>
      <label className="wide">Reason ({minReason}+ characters) <input type="text" name="reason" minLength={minReason} maxLength={1000} required value={v.reason} onChange={(e) => set({ reason: e.target.value })} /></label>
    </>
  );
}
