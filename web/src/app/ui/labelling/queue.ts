"use client";
// What every labelling page shares: which item is open, what has been saved, and the one save that may be running.
import { useCallback, useMemo, useSyncExternalStore } from "react";
import { useUrlState } from "@/lib/location";

/** One queued item. `label` is "" until someone gives one. */
export type Row = { id: string; label: string; note?: string; by?: string; labelled_at?: string | null };
type Saved = Omit<Row, "id">;
type Pick = { id: string; label: string };
export type State = {
  saved: Readonly<Record<string, Saved>>;
  /** Picks that did not reach the server, by item: shown until one does. */
  failed: Readonly<Record<string, { label: string; why: string }>>;
  saving: Pick | null;
  last: Pick | null;
  drafts: Readonly<Record<string, string>>;
};

const NOTE = (queue: string, id: string) => `ai-audit-note:${queue}:${id}`;
const stored = (key: string) => { try { return sessionStorage.getItem(key) ?? ""; } catch { return ""; } };
const store = (key: string, v: string) => {
  try { if (v) sessionStorage.setItem(key, v); else sessionStorage.removeItem(key); } catch { /* blocked or full */ }
};

/** One queue's labels for this page load. It outlives the page component, so a save still running when someone
 *  opens another page is still the only one, and its result is still there when they come back. */
export class LabelStore {
  private state: State = { saved: {}, failed: {}, saving: null, last: null, drafts: {} };
  private listeners = new Set<() => void>();
  constructor(private readonly name: string) {}

  get = () => this.state;
  subscribe = (fn: () => void) => { this.listeners.add(fn); return () => { this.listeners.delete(fn); }; };
  private put(patch: Partial<State>) { this.state = { ...this.state, ...patch }; this.listeners.forEach((fn) => fn()); }

  /** A note being typed, kept for this tab until it is saved with a label. */
  draft = (id: string) => this.state.drafts[id] ?? stored(NOTE(this.name, id));
  write = (id: string, note: string) => { store(NOTE(this.name, id), note); this.put({ drafts: { ...this.state.drafts, [id]: note } }); };

  /** Save one label. False when it failed, or when another save is running: two at once could land in either order
   *  and leave the server holding a label the page doesn't show. */
  async pick(id: string, label: string, save: (id: string, label: string, note: string) => Promise<Partial<Saved> | void>): Promise<boolean> {
    if (this.state.saving) return false;
    const note = this.draft(id);
    this.put({ saving: { id, label }, last: null });
    try {
      const got = await save(id, label, note);
      const failed = { ...this.state.failed };
      delete failed[id];
      this.put({ saved: { ...this.state.saved, [id]: { ...got, label } }, failed, last: { id, label } });
      if (note && this.draft(id) === note) this.write(id, ""); // more typed meanwhile is a new note
      return true;
    } catch (e) {
      this.put({ failed: { ...this.state.failed, [id]: { label, why: e instanceof Error ? e.message : String(e) } } });
      return false;
    } finally {
      this.put({ saving: null });
    }
  }
}

const stores = new Map<string, LabelStore>();
function storeOf(name: string): LabelStore {
  const s = stores.get(name) ?? new LabelStore(name);
  stores.set(name, s);
  return s;
}

/** The next item without a label after `from`, round to the start; null when every other item has one. */
export function nextWaiting(rows: readonly Row[], from: string | null): Row | null {
  const at = rows.findIndex((r) => r.id === from);
  for (let k = 1; k <= rows.length; k++) {
    const r = rows[(at + k) % rows.length];
    if (r && !r.label && r.id !== from) return r;
  }
  return null;
}

/** The item before or after `from`, passing over labelled ones when only waiting items are shown. */
export function beside(rows: readonly Row[], from: string | null, step: 1 | -1, waitingOnly: boolean): Row | null {
  for (let i = rows.findIndex((r) => r.id === from) + step; i >= 0 && i < rows.length; i += step) {
    const r = rows[i];
    if (r && !(waitingOnly && r.label)) return r;
  }
  return null;
}

/** The open item: the one the address names, else the first that waits, else (when labelled ones show) the first. */
export function opened(rows: readonly Row[], named: string, blind: boolean, waitingOnly: boolean): Row | null {
  const asked = blind ? rows[Number(named) - 1] : rows.find((r) => r.id === named);
  return asked ?? rows.find((r) => !r.label) ?? (waitingOnly ? null : rows[0] ?? null);
}

export type LabelQueue = {
  rows: readonly Row[] | undefined;
  current: Row | null;
  /** The item a save moves on to, so a page can load it early. */
  next: Row | null;
  at: number;
  waitingOnly: boolean;
  showOnlyWaiting: (on: boolean) => void;
  go: (id: string) => void;
  store: LabelStore;
  state: State;
};

/** `rows` are the queue in its own order (undefined until it loads). `blind`: an id can name the repo, so the address
 *  holds the item's place in the queue instead. `show`: whether labelled items are passed over at first. */
export function useLabelQueue(name: string, rows: readonly Row[] | undefined, { blind = false, show = "all" }: { blind?: boolean; show?: "all" | "waiting" } = {}): LabelQueue {
  const store = storeOf(name);
  const state = useSyncExternalStore(store.subscribe, store.get, store.get);
  const { state: url, set } = useUrlState({ item: "", show: show as string });
  const merged = useMemo(() => rows?.map((r) => ({ ...r, ...state.saved[r.id] })), [rows, state.saved]);
  // With no item in the address the first that waited on arrival is open. A save here must not change which that is:
  // the page would move by itself before the address says where to.
  const arrived = useMemo(() => {
    const saved = store.get().saved;
    return rows?.map((r) => ({ ...r, ...saved[r.id] }));
  }, [rows, store]);
  const waitingOnly = url.show === "waiting";
  const openId = arrived && opened(arrived, url.item, blind, waitingOnly)?.id;
  const current = merged?.find((r) => r.id === openId) ?? null;
  const next = merged ? nextWaiting(merged, current?.id ?? null) : null;
  const named = useCallback((id: string) => (blind ? (rows?.findIndex((r) => r.id === id) ?? -1) + 1 : id), [rows, blind]);
  const go = useCallback((id: string) => set({ item: named(id) }), [named, set]);
  const showOnlyWaiting = (on: boolean) => {
    const to = on && current?.label && next ? next : current;
    set({ show: on ? "waiting" : "all", ...(to ? { item: named(to.id) } : {}) });
  };
  return {
    rows: merged, current, next,
    at: merged && current ? merged.indexOf(current) : -1,
    waitingOnly, showOnlyWaiting, go, store, state,
  };
}
