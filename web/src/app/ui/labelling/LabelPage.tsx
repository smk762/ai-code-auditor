"use client";
import "./labelling.css";
import { type KeyboardEvent as KeyPress, type MouseEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Meter } from "@/components/marks";
import { Empty, FoldCard, PageHead, StaleNote, Waiting } from "@/components/ui";
import { ago, int, words } from "@/lib/format";
import { useKeys } from "@/lib/keys";
import { beside, type LabelQueue, nextWaiting, type Row } from "./queue";

export type Choice = {
  id: string;
  text: string;
  /** Its one-key shortcut. Given by the page: a long list gets none, so the first few aren't the easy ones. */
  keyed?: string;
  title?: string;
  /** Drawn dashed: what was chosen before, where the round shows it. */
  before?: boolean;
  /** In the select below the buttons. */
  rare?: boolean;
};

const DIGITS = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"];
export const numbered = (choices: readonly { id: string; text: string }[]): Choice[] => choices.map((c, k) => ({ ...c, keyed: DIGITS[k] }));

// The second click of a double click, or a held Enter, would label the item the first one moved on to, or take the
// label off again where there is nothing to move on to.
const once = (e: MouseEvent) => e.detail < 2;
const noRepeat = (e: KeyPress) => { if (e.repeat && e.key === "Enter") e.preventDefault(); };

/** A 404 from a queue's route: there is no round to label, which is not a failure. */
export const noRound = (error: string) => error.startsWith("404 ");

export type Tally = { total: number; answered: number; counted: number; waiting: number };

type Props = {
  title: string;
  q: LabelQueue;
  /** The queue's own read: its error, and what to show when there is no queue or nothing in it. */
  error: string;
  missing: ReactNode;
  empty: ReactNode;
  sub: (t: Tally) => ReactNode;
  how: ReactNode;
  /** Names the instructions: folding one round's away leaves another round's open. */
  howKey?: string;
  choices: readonly Choice[];
  /** The label that is a skip: an answer, but not counted. */
  skip?: string;
  /** Labels needed; all of them when left out. */
  goal?: number;
  /** Picking the chosen label again removes it. */
  clears?: boolean;
  notes?: boolean;
  save: (id: string, label: string, note: string) => Promise<Partial<Row> | void>;
  onSaved?: () => void;
  /** Whether the open item's evidence is on the page. No label can be given before it is. */
  ready: boolean;
  itemError?: string;
  retry?: () => void;
  children: ReactNode;
  after?: ReactNode;
};

/** A labelling page: the item and its evidence on one side, the choices on the other. */
export function LabelPage(p: Props) {
  const { q } = p;
  const rows = q.rows;
  const answered = rows?.filter((r) => r.label).length ?? 0;
  const counted = rows?.filter((r) => r.label && r.label !== p.skip).length ?? 0;
  const goal = p.goal ?? rows?.length ?? 0;
  const tally: Tally = { total: rows?.length ?? 0, answered, counted, waiting: (rows?.length ?? 0) - answered };
  return (
    <div className="labelling">
      <PageHead title={p.title} sub={rows?.length ? (
        <>
          <span className="head-progress">
            <Meter value={Math.min(counted, goal)} of={goal} tone={goal > 0 && counted >= goal ? "ok" : undefined}
              label={p.goal ? `${int(counted)} of the ${int(goal)} labels needed` : `${int(counted)} of ${int(goal)} labelled`} />
          </span>
          {p.sub(tally)}
        </>
      ) : undefined} />
      {!rows ? (noRound(p.error) ? <Empty>{p.missing}</Empty> : <Waiting error={p.error} />) : (
        <>
          <StaleNote error={p.error} />
          <FoldCard panel={`how${p.howKey ? `-${p.howKey}` : ""}`} title="How to label"><div className="how">{p.how}</div></FoldCard>
          {!rows.length ? <Empty>{p.empty}</Empty> : <Desk {...p} tally={tally} rows={rows} />}
          {p.after}
        </>
      )}
    </div>
  );
}

function Desk(p: Props & { tally: Tally; rows: readonly Row[] }) {
  const { q, rows, tally, choices, clears = true } = p;
  const { current, store, state } = q;
  const item = useRef<HTMLElement>(null);
  const arriving = useRef<string | null>(null); // the item a save moves on to: the keyboard goes there with it
  // Where the page is headed. The address, and so the item shown, follows a moment later: keys pressed in between
  // step from here, and a label is refused until the two agree.
  const heading = useRef<string | null>(null);
  const id = current?.id ?? null;
  useLayoutEffect(() => {
    heading.current = id;
    const came = !!id && arriving.current === id;
    arriving.current = null;
    if (!came) return;
    item.current?.focus({ preventScroll: true });
    if ((item.current?.getBoundingClientRect().top ?? 0) < 0) item.current?.scrollIntoView({ block: "start" });
  }, [id]);
  // Left while a save runs: its answer must not write this queue's item into the next page's address.
  useLayoutEffect(() => () => { heading.current = null; }, []);
  useEffect(() => { // it left the queue as that was read again: nothing to wait for
    if (!rows.some((r) => r.id === heading.current)) heading.current = id;
  }, [rows, id]);

  const failed = id ? state.failed[id] : undefined;
  const can = !!id && p.ready && !state.saving;
  const holds = (x: string | undefined) => rows.some((r) => r.id === x);
  const go = (to: string) => { if (holds(to)) { heading.current = to; q.go(to); } };
  const pick = async (choice: string) => {
    if (!current || !can || heading.current !== current.id) return;
    const from = current.id;
    const label = clears && current.label === choice ? "" : choice;
    q.go(from); // in the address from here on: reading the queue again can't move the page to another item
    if (!await store.pick(from, label, p.save)) return;
    p.onSaved?.();
    const saved = store.get().saved;
    const to = label ? nextWaiting(rows.map((r) => ({ ...r, ...saved[r.id] })), from) : null;
    if (!to || heading.current !== from) return; // the person has moved on themselves
    arriving.current = to.id;
    go(to.id);
  };

  const prev = beside(rows, id, -1, q.waitingOnly);
  const next = beside(rows, id, 1, q.waitingOnly);
  const step = (by: 1 | -1) => {
    const to = beside(rows, heading.current, by, q.waitingOnly);
    if (to) go(to.id);
  };
  const skip = () => {
    const to = nextWaiting(rows, heading.current);
    if (to) go(to.id);
  };
  const shown = choices.filter((c) => !c.rare);
  const rare = choices.filter((c) => c.rare);
  useKeys({
    // a held key repeats: without this one long press would label item after item
    ...Object.fromEntries(shown.flatMap((c) => (c.keyed ? [[c.keyed, (e: KeyboardEvent) => { if (!e.repeat) void pick(c.id); }]] : []))),
    ArrowLeft: () => step(-1), ArrowRight: () => step(1), n: skip,
  });

  const goal = p.goal ?? tally.total;
  const text = (label: string) => choices.find((c) => c.id === label)?.text ?? words(label);
  const elsewhere = Object.keys(state.failed).find((x) => x !== id && holds(x));
  const tone = (c: Choice) => [
    "choice", c.before ? "before" : "", current?.label === c.id ? "picked" : "",
    state.saving?.id === id && state.saving?.label === c.id ? "saving" : "", failed?.label === c.id ? "unsaved" : "",
  ].filter(Boolean).join(" ");

  return (
    <div className="desk">
      <section ref={item} className="card evidence" tabIndex={-1} aria-label={id ? `Item ${q.at + 1} of ${tally.total}` : "Item"} aria-busy={!!id && !p.ready && !p.itemError}>
        {!id ? <Empty>Nothing waits for a label.</Empty>
          : p.ready ? p.children
          : <><Waiting error={p.itemError} />{p.itemError && p.retry && <p><button type="button" className="secondary" onClick={p.retry}>Try again</button></p>}</>}
      </section>
      <section className="card answer" aria-label="Your label">
        <div className="progress" role="progressbar" aria-label={p.goal ? "Labels toward the minimum sample" : "Items labelled"}
          aria-valuemin={0} aria-valuemax={goal} aria-valuenow={Math.min(tally.counted, goal)}>
          <i data-done={tally.counted >= goal || undefined} style={{ width: `${goal ? Math.min(100, (100 * tally.counted) / goal) : 100}%` }} />
        </div>
        <p className="place">
          <strong>{id ? `${int(q.at + 1)} of ${int(tally.total)}` : `${int(tally.total)} in all`}</strong>
          <span className="muted">{int(tally.waiting)} waiting</span>
        </p>
        {id && (
          <>
            {p.notes && <NoteBox key={id} q={q} id={id} back={() => item.current?.focus()} />}
            <div className={`choices${shown.length > 12 ? " tight" : ""}`} role="group" aria-label="Label" onKeyDown={noRepeat}>
              {shown.map((c) => (
                <button key={c.id} type="button" className={tone(c)} aria-pressed={current?.label === c.id} aria-disabled={!can} title={c.title}
                  onClick={(e) => { if (once(e)) void pick(c.id); }}>
                  {c.keyed && <kbd>{c.keyed}</kbd>}<span>{c.text}</span>
                </button>
              ))}
            </div>
            {!!rare.length && <Rare key={`rare-${id}`} choices={rare} label={current?.label ?? ""} failed={failed?.label} can={can} pick={(c) => void pick(c)} />}
            {current?.label && current.by && (
              <p className="muted signed">Labelled {words(current.label)} by {current.by}{current.labelled_at ? ` ${ago(current.labelled_at)}` : ""}{current.note ? `: ${current.note}` : ""}</p>
            )}
          </>
        )}
        <div className="status" role="status">
          {state.saving ? <span className="muted">Saving…</span>
            : state.last ? (
              <span>
                {state.last.label ? <>Saved: {text(state.last.label)}.</> : "Cleared."}
                {!tally.waiting && state.last.label && " Every item has a label."}
                {state.last.id !== id && holds(state.last.id) && <> <button type="button" className="link" onClick={() => go(state.last?.id ?? "")}>Back to it</button></>}
              </span>
            ) : !tally.waiting ? <span className="muted">Every item has a label.</span> : null}
        </div>
        {failed && !state.saving && (
          <p className="err" role="alert">Not saved: {failed.label ? text(failed.label) : "removing the label"}. {failed.why} Pick again to retry.</p>
        )}
        {elsewhere && (
          <p className="err">
            Not saved on another item: <button type="button" className="link" onClick={() => go(elsewhere)}>open it</button>
          </p>
        )}
        <div className="moves">
          <button type="button" className="secondary" disabled={!prev} onClick={() => step(-1)}>← Previous</button>
          <button type="button" className="secondary" disabled={!next} onClick={() => step(1)}>Next →</button>
          <button type="button" className="secondary" disabled={!q.next} onClick={skip}>Next waiting</button>
        </div>
        <label className="only"><input type="checkbox" checked={q.waitingOnly} onChange={(e) => q.showOnlyWaiting(e.target.checked)} /> Only items waiting for a label</label>
        <p className="keys muted">
          Keys: {shown.filter((c) => c.keyed).map((c, i) => <span key={c.id}>{i ? " " : ""}<kbd>{c.keyed}</kbd></span>)}
          {shown.some((c) => c.keyed) && (shown.every((c) => c.keyed) ? " choose, " : ` ${shown.filter((c) => c.keyed).map((c) => c.text).join(", ")}, `)}
          <kbd>←</kbd> <kbd>→</kbd> move, <kbd>n</kbd> next waiting.
          {clears && " Pick the chosen label again to remove it."}
        </p>
      </section>
    </div>
  );
}

function NoteBox({ q, id, back }: { q: LabelQueue; id: string; back: () => void }) {
  const note = q.state.drafts[id] ?? q.store.draft(id);
  return (
    <div className="note">
      <label htmlFor="label-note">Note (optional)</label>
      <textarea id="label-note" rows={2} maxLength={500} value={note} onChange={(e) => q.store.write(id, e.target.value)}
        onKeyDown={(e) => { if (e.key === "Escape") { e.preventDefault(); back(); } }} />
      {note && <p className="hint">Saved with the label you pick. Until then it is kept in this tab. Esc leaves the box, so the keys work.</p>}
    </div>
  );
}

/** The long tail of choices. Choosing one only shows what it means: a save takes the button, since the arrow keys
 *  step through a select's options one by one. */
function Rare({ choices, label, failed, can, pick }: { choices: readonly Choice[]; label: string; failed?: string; can: boolean; pick: (id: string) => void }) {
  const held = choices.some((c) => c.id === (failed || label)) ? failed || label : "";
  const [at, setAt] = useState(held);
  const chosen = choices.find((c) => c.id === at);
  return (
    <div className="rare">
      <label>Another class <select value={at} onChange={(e) => setAt(e.target.value)}>
        <option value="">—</option>
        {choices.map((c) => <option key={c.id} value={c.id}>{c.text}</option>)}
      </select></label>
      <button type="button" className="secondary" aria-disabled={!can || !at} onKeyDown={noRepeat} onClick={(e) => { if (at && once(e)) pick(at); }}>
        {at && at === label ? "Remove it" : "Use it"}
      </button>
      {chosen?.title && <p className="hint">{chosen.title}</p>}
    </div>
  );
}

/** Text from a scanned repo, shown as written. */
export const Said = ({ children }: { children: ReactNode }) => <div className="said">{children}</div>;
export const Code = ({ children, label }: { children: string; label: string }) => <pre className="code" aria-label={label}>{children}</pre>;
export const Meta = ({ children }: { children: ReactNode }) => <div className="meta">{children}</div>;
/** Opens beside the labelling, so the place in the queue is kept. */
export const PackLink = ({ id, children = "open pack" }: { id: string; children?: ReactNode }) =>
  <a href={`/ui/packs/${encodeURIComponent(id)}`} target="_blank" rel="noopener">{children}</a>;
