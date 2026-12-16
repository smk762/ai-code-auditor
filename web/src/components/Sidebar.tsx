"use client";
import { ChevronRight, Monitor, Moon, PanelLeftClose, PanelLeftOpen, Sun } from "lucide-react";
import { useId, useState } from "react";
import { GROUPS, type NavGroup, type NavItem, type Place } from "@/lib/nav";
import { applyRail, applyTheme, RAIL_KEY, THEME_KEY, usePref } from "@/lib/prefs";
import { AppLink } from "./AppLink";
import { Icon } from "./Icon";
import { SearchButton } from "./Palette";

function Item({ item, place, tucked, onGo }: { item: NavItem; place: Place | null; tucked: boolean; onGo: () => void }) {
  const here = place?.item === item;
  const id = useId();
  // Open by itself on its own pages; a click on the arrow wins until the page changes away from or to this item.
  const [toggled, setToggled] = useState<{ here: boolean; open: boolean } | null>(null);
  const open = toggled && toggled.here === here ? toggled.open : here;
  const kids = item.children;
  return (
    <li data-tucked={tucked || undefined}>
      <div className="side-row" data-here={here || undefined}>
        <AppLink href={item.href} title={item.label} onClick={onGo}
          aria-current={here && !place?.child ? "page" : undefined}>
          <Icon name={item.icon} /><span className="side-text">{item.label}</span>
        </AppLink>
        {kids && (
          <button type="button" className="side-more" aria-expanded={open} aria-controls={id}
            aria-label={`${open ? "Close" : "Open"} the ${item.label} sub-menu`}
            onClick={() => setToggled({ here, open: !open })}>
            <ChevronRight size={14} aria-hidden="true" />
          </button>
        )}
      </div>
      {kids && (
        <ul id={id} className="side-sub" hidden={!open}>
          {kids.map((c) => (
            <li key={c.href}>
              <AppLink href={c.href} onClick={onGo} aria-current={place?.child === c ? "page" : undefined}>{c.label}</AppLink>
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}

function Group({ group, place, onGo }: { group: NavGroup; place: Place | null; onGo: () => void }) {
  const here = place?.group === group;
  const id = useId();
  const [folded, setFolded] = usePref(`ai-audit-nav-folded:${group.label}`);
  const open = folded !== "1";
  return (
    <section className="side-group" data-here={here || undefined}>
      <h2>
        <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setFolded(open ? "1" : "")}>
          <span>{group.label}</span><ChevronRight size={12} aria-hidden="true" />
        </button>
      </h2>
      {/* A folded group still shows the page you are on, so the menu always says where you are. The rest are hidden
          by the stylesheet, not left out: the strip of icons has no heading to unfold a group with, so it shows all. */}
      <ul id={id}>
        {group.items.map((i) => <Item key={i.href} item={i} place={place} tucked={!open && place?.item !== i} onGo={onGo} />)}
      </ul>
    </section>
  );
}

const THEMES = [["", "Auto", Monitor], ["light", "Light", Sun], ["dark", "Dark", Moon]] as const;

function ThemeButton() {
  const [theme, setTheme] = usePref(THEME_KEY);
  const at = Math.max(0, THEMES.findIndex(([v]) => v === theme));
  const [, label, I] = THEMES[at] ?? THEMES[0];
  return (
    <button type="button" className="side-tool" title={`Theme: ${label}`} onClick={() => {
      const next = (THEMES[(at + 1) % THEMES.length] ?? THEMES[0])[0];
      setTheme(next);
      applyTheme(next);
      document.dispatchEvent(new Event("ui:themechange")); // charts re-read their colours
    }}>
      <I size={16} aria-hidden="true" /><span className="side-text">Theme: {label}</span>
    </button>
  );
}

/** The menu. On a wide screen it folds to a strip of icons; on a narrow one it is a drawer (`open`). */
export function Sidebar({ place, open, onGo }: { place: Place | null; open: boolean; onGo: () => void }) {
  const [rail, setRail] = usePref(RAIL_KEY);
  const folded = rail === "rail";
  return (
    <nav id="sidebar" className="sidebar" aria-label="Main" data-open={open || undefined}>
      <AppLink className="brand" href="/" title="ai-code-auditor" onClick={onGo}>
        <ShieldMark /><span className="side-text">ai-code-auditor</span>
      </AppLink>
      <SearchButton onGo={onGo} />
      <div className="side-scroll">
        {GROUPS.map((g) => <Group key={g.label} group={g} place={place} onGo={onGo} />)}
      </div>
      <div className="side-foot">
        <ThemeButton />
        <button type="button" className="side-tool side-fold" aria-pressed={folded} title={folded ? "Widen the menu" : "Fold the menu"}
          onClick={() => {
            const next = folded ? "" : "rail";
            setRail(next);
            applyRail(next);
          }}>
          {folded ? <PanelLeftOpen size={16} aria-hidden="true" /> : <PanelLeftClose size={16} aria-hidden="true" />}
          <span className="side-text">Fold menu</span>
        </button>
      </div>
    </nav>
  );
}

function ShieldMark() {
  return (
    <svg viewBox="0 0 16 16" width="18" height="18" aria-hidden="true">
      <path d="M8 1.5 13.5 3.6v4.1c0 3.3-2.3 5.7-5.5 6.8-3.2-1.1-5.5-3.5-5.5-6.8V3.6Z" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="m5.4 8 1.9 1.9 3.4-3.7" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}
