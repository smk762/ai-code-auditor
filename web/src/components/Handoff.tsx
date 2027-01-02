"use client";
// Handing packs to a coding agent. The text comes from GET /audit/work/handoff, so a page and an agent that calls the
// API get the same instructions.
import { useCallback, useRef, useState } from "react";
import { apiUrl, get, type Json } from "@/lib/api";
import { copyFrom, copyLater } from "@/lib/clipboard";
import { int } from "@/lib/format";

type Handoff = Json<"/audit/work/handoff">;
/** `repo`: what the hand-off was asked for ("" every repo), so a page can keep it to that repo, whether it is waiting,
 *  failed or got. */
type State = { open: boolean; busy: boolean; error: string; copied: boolean; got: Handoff | null; link: string; repo: string };
const CLOSED: State = { open: false, busy: false, error: "", copied: false, got: null, link: "", repo: "" };

/** "3 left out (status is claimed; no such pack)", or "". A reason's date is dropped, so one reason is said once. */
export function skippedNote(skipped: Handoff["skipped"]): string {
  if (!skipped.length) return "";
  const whys = [...new Set(skipped.map((s) => (s.why.split(":")[0] ?? "").replace(/ \(\d{4}-\d\d-\d\d\)$/, "")))];
  return `${int(skipped.length)} left out (${whys.join("; ")})`;
}

/** `handOff(ids, repo)` fetches and copies the instruction in one click; put `<HandoffBox>` where it should show.
 *  Without a repo the ids may span repos: one part each, the 25 most severe per repo. `named`: a person picked these
 *  packs, so they go before the open pull requests an agent would otherwise be told to clear first. */
export function useHandoff() {
  const [state, setState] = useState<State>(CLOSED);
  const turn = useRef(0);
  const handOff = useCallback(async (ids: string[], repo = "", named = false) => {
    const mine = ++turn.current;
    const query = { ids: ids.join(","), repo, ...(named ? { named } : {}) };
    const job = get("/audit/work/handoff", { query }) as Promise<Handoff>;
    const copying = copyLater(job.then((h) => h.instruction || h.prompt));
    setState({ ...CLOSED, open: true, busy: true, repo });
    try {
      const got = await job;
      const copied = await copying;
      if (turn.current === mine) setState({ open: true, busy: false, error: "", copied, got, link: apiUrl("/audit/work/handoff", { query }), repo });
    } catch (e) {
      if (turn.current === mine) setState({ ...CLOSED, open: true, error: e instanceof Error ? e.message : String(e), repo });
    }
  }, []);
  const close = useCallback(() => { turn.current++; setState(CLOSED); }, []);
  return { state, handOff, close };
}

export function HandoffBox({ state, close }: { state: State; close: () => void }) {
  const box = useRef<HTMLTextAreaElement>(null);
  const [again, setAgain] = useState<{ of: Handoff; ok: boolean } | null>(null);
  if (!state.open) return null;
  const { got } = state;
  const copied = again && again.of === got ? again.ok : state.copied;
  return (
    <div className="handoff" role="region" aria-label="Agent hand-off">
      {state.busy && <p className="hint">Fetching the instructions…</p>}
      {state.error && <p className="err" role="alert">Could not fetch the hand-off: {state.error}</p>}
      {got && (
        <>
          <p className="hint">
            Paste this into a coding agent (Claude Code, Cursor) opened in the repo. It fetches the full instructions
            from <a href={state.link}>the audit API</a>, so a loop can do the same without this page.
          </p>
          <textarea ref={box} readOnly rows={3} value={got.instruction || got.prompt} aria-label="Agent instruction" />
          {got.instruction && <details><summary>What the agent will read</summary><textarea readOnly rows={14} value={got.prompt} aria-label="Full instructions" /></details>}
        </>
      )}
      <div className="row">
        {/* the hand-off button already copied it: this is for when that failed, or to copy it again */}
        {got && <button type="button" className={copied ? "secondary" : "primary"} onClick={async () => { if (box.current) setAgain({ of: got, ok: await copyFrom(box.current) }); }}>{copied ? "Copy again" : "Copy"}</button>}
        <button type="button" className="secondary" onClick={close}>Close</button>
        <span className="muted" role="status">
          {got && [copied ? "Copied." : "Not copied yet: press Copy.", `${int(got.ids.length)} handed over`, skippedNote(got.skipped)].filter(Boolean).join(" · ")}
        </span>
      </div>
    </div>
  );
}

/** A line of text to copy, with its button. For a hand-off whose text the page already has. */
export function CopyLine({ text, label, rows = 2 }: { text: string; label: string; rows?: number }) {
  const box = useRef<HTMLTextAreaElement>(null);
  const [done, setDone] = useState<{ of: string; ok: boolean } | null>(null);
  return (
    <div className="handoff">
      <textarea ref={box} readOnly rows={rows} value={text} aria-label={label} />
      <div className="row">
        <button type="button" className="primary" onClick={async () => { if (box.current) setDone({ of: text, ok: await copyFrom(box.current) }); }}>Copy</button>
        <span className="muted" role="status">{done?.of === text ? (done.ok ? "Copied." : "Could not copy: select the text and copy it.") : ""}</span>
      </div>
    </div>
  );
}
