"use client";
import { useEffect } from "react";

/** Go to the `#section` in the address once the content that holds it has arrived: the browser looked for it before
 *  the page had any. */
export function useHashScroll(ready: boolean) {
  useEffect(() => {
    if (!ready || window.location.hash.length < 2) return;
    let id = window.location.hash.slice(1);
    try { id = decodeURIComponent(id); } catch { /* as written */ }
    document.getElementById(id)?.scrollIntoView();
  }, [ready]);
}
