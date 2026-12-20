"use client";
// Small per-browser preferences: theme, the sidebar's width, which menu groups are folded.
// Read through useSyncExternalStore so every component that shows one agrees.
import { useCallback, useSyncExternalStore } from "react";

const listeners = new Set<() => void>();
const changed = () => listeners.forEach((fn) => fn());
const mem = new Map<string, string>(); // last write, when localStorage is blocked or setItem failed

function read(key: string): string {
  // setItem can throw (quota, older Safari private mode) while getItem still returns the old value.
  if (mem.has(key)) return mem.get(key) ?? "";
  try { return localStorage.getItem(key) ?? ""; } catch { return ""; }
}
function write(key: string, value: string) {
  mem.set(key, value);
  try { if (value) localStorage.setItem(key, value); else localStorage.removeItem(key); } catch { /* blocked — read keeps mem */ }
  changed();
}
function subscribe(fn: () => void) {
  listeners.add(fn);
  window.addEventListener("storage", fn);
  return () => { listeners.delete(fn); window.removeEventListener("storage", fn); };
}

export function usePref(key: string): [string, (v: string) => void] {
  const value = useSyncExternalStore(subscribe, () => read(key), () => "");
  return [value, useCallback((v: string) => write(key, v), [key])];
}

/** Change a stored value from what is stored now. An effect needs this rather than usePref's value, which is still ""
 *  in the first effects after a page load (the exported HTML has no stored values). */
export const updatePref = (key: string, change: (was: string) => string) => write(key, change(read(key)));

export const THEME_KEY = "ai-audit-theme";
export const RAIL_KEY = "ai-audit-sidebar";

export function applyTheme(theme: string) {
  const root = document.documentElement;
  if (theme === "light" || theme === "dark") root.setAttribute("data-theme", theme);
  else root.removeAttribute("data-theme");
}

export function applyRail(rail: string) {
  if (rail === "rail") document.documentElement.setAttribute("data-sidebar", "rail");
  else document.documentElement.removeAttribute("data-sidebar");
}

// Chosen in another tab: that value wins over one this tab cached, then the page follows theme and menu width.
if (typeof window !== "undefined") window.addEventListener("storage", (e) => {
  if (e.storageArea && e.storageArea !== localStorage) return;
  if (e.key === null) mem.clear();
  else mem.set(e.key, e.newValue ?? "");
  if (e.key === null || e.key === THEME_KEY) { applyTheme(read(THEME_KEY)); document.dispatchEvent(new Event("ui:themechange")); }
  if (e.key === null || e.key === RAIL_KEY) applyRail(read(RAIL_KEY));
});

/** Runs in <head> before the first paint, so a saved theme or a folded sidebar never flashes the other way. */
export const BOOT = `try{var d=document.documentElement,t=localStorage.getItem("${THEME_KEY}");` +
  `if(t==="light"||t==="dark")d.setAttribute("data-theme",t);` +
  `if(localStorage.getItem("${RAIL_KEY}")==="rail")d.setAttribute("data-sidebar","rail")}catch(e){}`;
