"use client";
import { Menu, Search, X } from "lucide-react";
import { usePathname } from "next/navigation";
import { type ReactNode, Suspense, useEffect, useState } from "react";
import { locate } from "@/lib/nav";
import { useKeys } from "@/lib/keys";
import { AlertBar } from "./AlertBar";
import { AppLink } from "./AppLink";
import { openSearch, Palette } from "./Palette";
import { Sidebar } from "./Sidebar";
import { TokenPrompt } from "./TokenPrompt";

/** The section's sub-menu across the top of its pages, the same entries as under it in the sidebar. */
function SubNav({ path }: { path: string }) {
  const place = locate(path);
  if (!place?.item.children) return null;
  return (
    <nav className="subnav" aria-label={place.item.label}>
      {place.item.children.map((c) => (
        <AppLink key={c.href} href={c.href} aria-current={place.child === c ? "page" : undefined}>{c.label}</AppLink>
      ))}
    </nav>
  );
}

/** Scroll a box just far enough to show its current entry: the last one drawn, since a sub-menu's is hidden in the strip
 *  of icons and its section's row stands for it. Not `scrollIntoView`, which would move the page too. */
function reveal(box: Element | null) {
  const here = [...(box?.querySelectorAll("[aria-current='page'], .side-row[data-here]") ?? [])];
  const at = here.filter((e) => e.getClientRects().length).at(-1)?.getBoundingClientRect();
  if (!box || !at) return;
  const b = box.getBoundingClientRect();
  box.scrollLeft += Math.min(0, at.left - b.left) + Math.max(0, at.right - b.right);
  box.scrollTop += Math.min(0, at.top - b.top) + Math.max(0, at.bottom - b.bottom);
}

/** The page's path as the menu knows it. On a detail page the exported file is a placeholder (`/ui/runs/_`), which
 *  sits in the same place in the menu as the real address. */
export function Shell({ children }: { children: ReactNode }) {
  const path = usePathname() || "/";
  // The drawer belongs to the page it was opened on: going anywhere closes it.
  const [drawerOn, setDrawerOn] = useState<string | null>(null);
  const open = drawerOn === path;
  const close = () => setDrawerOn(null);
  const place = locate(path);
  useKeys({ Escape: open ? close : undefined });
  useEffect(() => {
    reveal(document.querySelector(".side-scroll"));
    reveal(document.querySelector(".subnav"));
  }, [path]);
  useEffect(() => {
    document.body.classList.toggle("drawer-open", open);
    return () => document.body.classList.remove("drawer-open");
  }, [open]);
  return (
    <div className="shell">
      <a className="skip" href="#main">Skip to content</a>
      <header className="topbar">
        <button type="button" aria-label={open ? "Close the menu" : "Open the menu"} aria-expanded={open} aria-controls="sidebar"
          onClick={() => setDrawerOn(open ? null : path)}>
          {open ? <X size={18} aria-hidden="true" /> : <Menu size={18} aria-hidden="true" />}
        </button>
        <span className="where">{place ? `${place.group.label} › ${place.item.label}` : "ai-code-auditor"}</span>
        <button type="button" className="topbar-search" aria-label="Search" onClick={openSearch}><Search size={18} aria-hidden="true" /></button>
      </header>
      <Sidebar place={place} open={open} onGo={close} />
      {open && <div className="scrim" onClick={close} />}
      <main id="main" tabIndex={-1}>
        <AlertBar />
        <SubNav path={path} />
        {/* Pages read the address bar (filters, ids), which the exported HTML doesn't have. */}
        <Suspense fallback={<p className="empty">Loading…</p>}>{children}</Suspense>
      </main>
      <TokenPrompt />
      <Palette />
    </div>
  );
}
