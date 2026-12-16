"use client";
import { useEffect, useRef } from "react";

const TYPING = "input, textarea, select, [contenteditable='true']";

/** Page-wide keys, off while typing in a field, while a dialog is open, and with Ctrl, Alt or Cmd held (those belong
 *  to the browser). An undefined handler leaves its key alone. */
export function useKeys(map: Record<string, (() => void) | undefined>) {
  const now = useRef(map);
  useEffect(() => { now.current = map; });
  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.key !== "Escape" && (e.target as Element | null)?.closest?.(TYPING)) return;
      if (document.querySelector("dialog[open]")) return;
      const fn = now.current[e.key];
      if (fn) { e.preventDefault(); fn(); }
    };
    document.addEventListener("keydown", on);
    return () => document.removeEventListener("keydown", on);
  }, []);
}
