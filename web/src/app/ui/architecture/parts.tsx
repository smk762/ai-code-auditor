"use client";
// What the architecture pages share: filter chips, a pack's status, and saving a decision.
import { type KeyboardEvent, type ReactNode, useCallback, useRef, useState } from "react";
import "./architecture.css";
import { AppLink } from "@/components/AppLink";
import { ApiError } from "@/lib/api";
import { int, words } from "@/lib/format";
import { packUrl } from "@/lib/links";

/** An axis tick for a count: whole numbers only, so a chart of ones and twos has no "0.5" on its axis. */
export const wholeTick = (n: number) => (Number.isInteger(n) ? int(n) : "");

export const candidateUrl = (id: string) => `/ui/architecture/extraction/${encodeURIComponent(id)}`;
export const cycleUrl = (id: string) => `/ui/architecture/cycles/${encodeURIComponent(id)}`;

/** What a candidate or cycle can be: still to decide, or decided one way. */
export const VIEWS = { open: "To decide", approved: "Approved", dismissed: "Dismissed" } as const;
export type View = keyof typeof VIEWS;
export const asView = (v: string): View => (Object.hasOwn(VIEWS, v) ? (v as View) : "open");
export const noneIn = (v: View) => (v === "open" ? "Nothing left to decide." : `Nothing ${VIEWS[v].toLowerCase()} yet.`);

export function Chips({ label, value, options, onChange }: {
  label: string; value: string; options: { value: string; label: string; count: number }[]; onChange: (v: string) => void;
}) {
  return (
    <div className="arch-chips" role="group" aria-label={label}>
      {options.map((o) => (
        <button key={o.value} type="button" aria-pressed={o.value === value} onClick={() => onChange(o.value)}>{o.label} {int(o.count)}</button>
      ))}
    </div>
  );
}

const TONE: Record<string, string> = { claimed: "warn", in_progress: "warn", unverified: "warn", resolved: "ok" };
export function PackLink({ pack }: { pack: { id: string; status: string } }) {
  return <a className={`status ${TONE[pack.status] ?? ""}`} href={packUrl(pack.id)}>pack {words(pack.status)}</a>;
}

export const RepoLink = ({ name }: { name: string }) => <AppLink href={`/ui/repos?${new URLSearchParams({ q: name })}`}>{name}</AppLink>;

/** Only an open or unverified pack is handed to an agent; any other status is someone's work, or finished. */
export const canHandOff = (pack: { status: string } | null) => !!pack && ["open", "unverified"].includes(pack.status);

/** One save at a time. `save` runs the write and keeps its error; `said` is what the last one that worked reported. */
export function useSave() {
  const running = useRef(false);
  const [state, setState] = useState<{ busy: boolean; error: string; said: ReactNode }>({ busy: false, error: "", said: null });
  const save = useCallback(async (failed: string, write: () => Promise<ReactNode>) => {
    if (running.current) return false;
    running.current = true;
    setState({ busy: true, error: "", said: null });
    try {
      const said = await write();
      setState({ busy: false, error: "", said });
      return true;
    } catch (e) {
      setState({ busy: false, error: `${failed}: ${e instanceof Error ? e.message : String(e)}`, said: null });
      return false;
    } finally {
      running.current = false;
    }
  }, []);
  const refuse = useCallback((error: string) => setState({ busy: false, error, said: null }), []);
  return { ...state, save, refuse };
}

/** False only when the API says there is no such item; any other failure is left for the reload to report. */
export const isThere = (read: Promise<unknown>) => read.then(() => true, (e: unknown) => !(e instanceof ApiError && e.status === 404));

/** The result of the last save, and the way on to the next item in the list. */
export function Said({ error, said, next }: { error: string; said: ReactNode; next?: (() => void) | undefined }) {
  return (
    <div className="arch-said">
      <span role="status">{said && <span className="status ok">{said}</span>}</span>
      {said && next && <button type="button" className="secondary" onClick={next}>Next one</button>}
      {error && <span className="err" role="alert">{error}</span>}
    </div>
  );
}

/** For a form inside the side panel: the first Escape leaves the field, so it never throws away a half-written note
 *  by closing the panel. */
export function leaveFieldFirst(e: KeyboardEvent<HTMLFormElement>) {
  if (e.key !== "Escape" || !(e.target instanceof HTMLElement) || !e.target.matches("input, textarea")) return;
  e.preventDefault();
  e.target.blur();
}

export const AUTH_HINT = "Deciding needs the API token or auth code.";
