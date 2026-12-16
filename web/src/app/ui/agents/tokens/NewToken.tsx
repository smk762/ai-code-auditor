"use client";
import { useEffect, useRef, useState } from "react";
import { copyFrom } from "@/lib/clipboard";

export type Shown = { line: string; file: string; host: string; why: string };

/** The one time a new token is on screen. It lives in this component's props alone: nothing writes it to storage, the
 *  address, the answer cache or the console, and leaving the page drops it (pagehide, because a page kept for the Back
 *  button would still hold it). */
export function NewToken({ shown, close }: { shown: Shown; close: () => void }) {
  const box = useRef<HTMLTextAreaElement>(null);
  const card = useRef<HTMLElement>(null);
  const [copied, setCopied] = useState("");
  useEffect(() => { card.current?.scrollIntoView({ block: "nearest" }); card.current?.focus({ preventScroll: true }); }, []);
  useEffect(() => {
    window.addEventListener("pagehide", close);
    return () => window.removeEventListener("pagehide", close);
  }, [close]);
  return (
    <section ref={card} className="card new-token" aria-label="New token" tabIndex={-1}>
      <h2>New token: copy it now</h2>
      <p className="err">{shown.why}</p>
      <p className="hint">
        Put this line in <code>{shown.file}</code> on <b>{shown.host || "the machine that runs it"}</b> (replacing the
        variable&apos;s old line), readable by its owner only. It is never shown again; close this box once it is copied.
      </p>
      <div className="handoff">
        {/* autocomplete off: browsers otherwise keep a field's text to restore it after a reload */}
        <textarea ref={box} readOnly rows={2} autoComplete="off" spellCheck={false} value={shown.line} aria-label="Suite file line with the new token" />
        <div className="row">
          <button type="button" className="primary" onClick={async () => {
            if (box.current) setCopied(await copyFrom(box.current) ? "Copied." : "Could not copy: select the line and copy it.");
          }}>Copy</button>
          <button type="button" className="secondary" onClick={close}>Close</button>
          <span className="muted" role="status">{copied}</span>
        </div>
      </div>
    </section>
  );
}
