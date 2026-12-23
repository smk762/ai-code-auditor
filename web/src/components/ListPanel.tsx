"use client";
// A list whose rows open in a panel beside it. The open item is `?open=<id>` in the address, so Back closes it and
// a shared link opens it; the rows underneath keep their filters, sort and scroll position.
import { Maximize2, X } from "lucide-react";
import { type MouseEvent, type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useKeys } from "@/lib/keys";
import { useUrlState } from "@/lib/location";
import { around, useRecordTrail, useScrollMemory } from "@/lib/trail";
import { Stepper } from "./Crumbs";

const OPEN = { open: "" };

export type ListPanel = {
  openId: string | null;
  show: (id: string) => void;
  close: () => void;
  ids: readonly string[];
  urlOf: (id: string) => string;
  /** Tells the panel the rows as the table draws them, once sorted or filtered (DataTable's `order`). */
  order: (ids: readonly string[]) => void;
};

const same = (a: readonly string[], b: readonly string[]) => a.length === b.length && a.every((x, i) => x === b[i]);

/** `list` names the list for its detail pages' previous/next; `ids` are the rows read, in order (undefined until
 *  they load); `urlOf` is an item's full page. Next and previous go by `ids` until the table says, through `order`,
 *  which of them it draws and in what order. */
export function useListPanel(list: string, given: readonly string[] | undefined, urlOf: (id: string) => string): ListPanel {
  const { state, set, push } = useUrlState(OPEN);
  const openId = state.open || null;
  const [drawn, setDrawn] = useState<readonly string[] | null>(null);
  const order = useCallback((to: readonly string[]) => setDrawn((was) => (was && same(was, to) ? was : to)), []);
  // The table's order holds only for the rows it was drawn from: after a new read, the rows as read until it draws again.
  const ids = useMemo(() => {
    if (!given || !drawn) return given;
    const read = new Set(given);
    return drawn.every((id) => read.has(id)) ? drawn : given;
  }, [given, drawn]);
  useRecordTrail(list, ids);
  useScrollMemory(ids !== undefined);
  // Opening adds a history entry, so Back closes it; stepping through items replaces that one.
  const show = useCallback((id: string) => (openId ? set({ open: id }) : push({ open: id })), [openId, set, push]);
  const close = useCallback(() => set({ open: "" }), [set]);
  return { openId, show, close, ids: ids ?? [], urlOf, order };
}

/** A row's link: a plain click opens the panel; with Ctrl, Cmd, Shift or the middle button it is the full page. */
export function RowLink({ panel, id, className, children }: { panel: ListPanel; id: string; className?: string; children: ReactNode }) {
  const open = (e: MouseEvent) => {
    if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    panel.show(id);
  };
  return <a href={panel.urlOf(id)} className={className} data-row={id} aria-current={panel.openId === id ? "true" : undefined} onClick={open}>{children}</a>;
}

/** For the row's <tr>: marks the open one, and a click anywhere in it opens it, except on a link or control, or at the
 *  end of selecting text. The keyboard's way in is the <RowLink>. */
export function rowProps(panel: ListPanel, id: string) {
  return {
    "data-open": panel.openId === id || undefined,
    onClick: (e: MouseEvent<HTMLElement>) => {
      if ((e.target as Element).closest("a, button, input, select, textarea, label, summary") || window.getSelection()?.toString()) return;
      panel.show(id);
    },
  };
}

/** The panel itself. `children` draws the open item; keys: J next, K previous, Esc close. `full` names the link to
 *  the item's own address, for an item whose page is on another site; null for one with no page of its own. */
export function SidePanel({ panel, label, full = "Full page", children }: {
  panel: ListPanel; label: string; full?: string | null; children: (id: string) => ReactNode;
}) {
  const { openId, ids } = panel;
  const { at, prev, next } = around(ids, openId);
  const box = useRef<HTMLElement>(null);
  const was = useRef<string | null>(null);
  // The address changes at once and the page a moment later, so a quick second key goes by the address.
  const here = () => new URLSearchParams(window.location.search).get("open") || openId;
  const step = (by: "prev" | "next") => () => { const to = around(ids, here())[by]; if (to) panel.show(to); };
  const close = () => { was.current = here(); panel.close(); };
  useKeys(openId ? { Escape: close, j: step("next"), k: step("prev") } : {});

  useEffect(() => {
    // An item can be on the page twice (a graph and its table): the one in view is the one it was opened from.
    const rowLink = (id: string) => {
      const all = [...document.querySelectorAll<HTMLElement>(`[data-row="${CSS.escape(id)}"]`)];
      return all.find((e) => { const r = e.getBoundingClientRect(); return r.bottom > 0 && r.top < window.innerHeight; }) ?? all[0];
    };
    if (openId && openId !== was.current) {
      box.current?.focus({ preventScroll: true });
      box.current?.scrollTo(0, 0);
      rowLink(openId)?.scrollIntoView({ block: "nearest" });
    } else if (!openId && was.current) {
      rowLink(was.current)?.focus({ preventScroll: true }); // closed: the keyboard is back on the row it came from
    }
    was.current = openId;
  }, [openId]);

  if (!openId) return null;
  return (
    <aside ref={box} className="side-panel" role="region" aria-label={label} tabIndex={-1}>
      <div className="side-panel-bar">
        {at >= 0 && <Stepper at={at} of={ids.length} prev={prev} next={next}
          link={(to, l, body) => <button type="button" className="btn" title={l} aria-label={l} onClick={() => panel.show(to)}>{body}</button>} />}
        {full && <a className="btn" href={panel.urlOf(openId)}><Maximize2 size={13} aria-hidden="true" /> {full}</a>}
        <button type="button" className="btn" title="Close (Esc)" aria-label="Close" onClick={close}><X size={14} aria-hidden="true" /></button>
      </div>
      <div className="side-panel-body" key={openId}>{children(openId)}</div>
    </aside>
  );
}
