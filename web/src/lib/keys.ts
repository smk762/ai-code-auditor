"use client";
import { useLayoutEffect, useRef } from "react";

// a checkbox takes no letters, so it doesn't switch the page's keys off after a click
const TYPING = "input:not([type='checkbox']), textarea, select, [contenteditable='true']";

/** Page-wide keys, off while typing in a field, while a dialog is open, and with Ctrl, Alt or Cmd held (those belong
 *  to the browser). An undefined handler leaves its key alone. A handler that
 *  writes should drop a held key: `if (e.repeat) return`. */
export function useKeys(map: Record<string, ((e: KeyboardEvent) => void) | undefined>) {
  // layout effects: a key pressed as soon as the page shows something finds its handler
  const now = useRef(map);
  useLayoutEffect(() => { now.current = map; });
  useLayoutEffect(() => {
    const on = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.key !== "Escape" && (e.target as Element | null)?.closest?.(TYPING)) return;
      if (document.querySelector("dialog[open]")) return;
      const fn = now.current[e.key];
      if (fn) { e.preventDefault(); fn(e); }
    };
    document.addEventListener("keydown", on);
    return () => document.removeEventListener("keydown", on);
  }, []);
}
