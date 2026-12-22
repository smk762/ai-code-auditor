"use client";
// The info icon beside a word that needs explaining. Its text opens on hover, on keyboard focus and on a click or
// tap, in the browser's top layer (the Popover API), so no card, table or scrolling box can clip it; where it goes
// is measured against the screen (lib/place.ts). Styles: `.infotip` in src/app/globals.css.
import { Info } from "lucide-react";
import { type ReactNode, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { define, type Term, termName } from "@/lib/glossary";
import { place } from "@/lib/place";

type Props =
  /** A glossary term: the text is its definition, the same on every page. */
  | { term: Term; label?: string; children?: undefined }
  /** Words of this page's own. `label` names the icon for a screen reader ("About spend per call"). */
  | { term?: undefined; label: string; children: ReactNode };

const LEAVE_MS = 150; // long enough to move the pointer from the icon onto the text

/** An info icon that shows a term's definition (`term`) or its own text (`children`). Hover or focus shows it, a
 *  click or tap keeps it open, and Escape, a click elsewhere, leaving the icon or scrolling it out of sight closes it. A screen
 *  reader reads the text as the icon's description. */
export function InfoTip({ term, label, children }: Props) {
  const id = useId();
  const wrap = useRef<HTMLSpanElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const tip = useRef<HTMLSpanElement>(null);
  const leaving = useRef<ReturnType<typeof setTimeout>>(undefined);
  // "peek": shown while pointed at. "focus": shown because the keyboard came to the icon, so it stays until the
  // focus leaves, wherever the pointer goes. "kept": opened by a click, so it stays when the pointer leaves.
  const [open, setOpen] = useState<false | "peek" | "focus" | "kept">(false);
  const stay = () => clearTimeout(leaving.current);
  useEffect(() => stay, []);

  useLayoutEffect(() => {
    const el = tip.current, anchor = button.current;
    if (!el || !anchor || !open) return;
    const top = typeof el.showPopover === "function"; // without the Popover API it is a fixed box, shown by [data-open]
    if (top && !el.matches(":popover-open")) el.showPopover();
    el.dataset.open = "";
    const shut = () => setOpen(false);
    // Placed against the screen, so it is placed again when the page scrolls under it, and closed once its icon has
    // scrolled out of sight.
    const put = () => {
      const box = anchor.getBoundingClientRect();
      const view = { width: document.documentElement.clientWidth, height: window.innerHeight };
      if (box.bottom < 0 || box.top > view.height || box.right < 0 || box.left > view.width) return shut();
      const at = place(box, { width: el.offsetWidth, height: el.offsetHeight }, view);
      el.style.left = `${at.left}px`;
      el.style.top = `${at.top}px`;
    };
    put();
    const away = (e: PointerEvent) => { if (!wrap.current?.contains(e.target as Node)) shut(); };
    const key = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault(); // Escape closes the tip only: not the window or the panel it sits in
      e.stopPropagation();
      shut();
    };
    document.addEventListener("pointerdown", away);
    document.addEventListener("keydown", key, true);
    window.addEventListener("scroll", put, true);
    window.addEventListener("resize", put);
    return () => {
      document.removeEventListener("pointerdown", away);
      document.removeEventListener("keydown", key, true);
      window.removeEventListener("scroll", put, true);
      window.removeEventListener("resize", put);
      delete el.dataset.open;
      if (top && el.matches(":popover-open")) el.hidePopover();
    };
  }, [open]);

  return (
    <span className="infotip" ref={wrap}
      onMouseEnter={() => { stay(); setOpen((o) => o || "peek"); }}
      onMouseLeave={() => {
        stay();
        // only a tip the pointer opened: one shown for the keyboard stays while its icon has the focus. The focus
        // alone doesn't say which it was, since a click leaves the focus on the icon after the tip is closed again.
        leaving.current = setTimeout(() => setOpen((o) => (o === "peek" ? false : o)), LEAVE_MS);
      }}>
      <button type="button" ref={button} aria-label={label ?? (term ? `About ${termName(term)}` : "About this")} aria-describedby={id}
        onFocus={(e) => {
          const keys = e.currentTarget.matches(":focus-visible"); // the keyboard, not a press of the pointer
          setOpen((o) => (keys && o === "peek" ? "focus" : o || "focus"));
        }}
        // a press on the tip's own text takes the focus off the icon: the tip stays, so its text can be selected
        onBlur={(e) => { if (!wrap.current?.contains(e.relatedTarget as Node | null)) setOpen(false); }}
        onClick={(e) => { e.stopPropagation(); stay(); setOpen((o) => (o === "kept" ? false : "kept")); }}>
        <Info size={13} strokeWidth={2} aria-hidden="true" />
      </button>
      <span role="tooltip" id={id} popover="manual" ref={tip} tabIndex={-1}
        onBlur={(e) => { if (!wrap.current?.contains(e.relatedTarget as Node | null)) setOpen(false); }}>{term ? define(term) : children}</span>
    </span>
  );
}
