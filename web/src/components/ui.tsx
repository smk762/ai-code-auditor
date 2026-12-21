"use client";
// The small shared pieces: cards, number tiles, badges, notes. Classes are in src/app/globals.css.
import { ChevronDown, Info } from "lucide-react";
import { type ReactNode, useId, useState } from "react";
import { SEVERITIES, words } from "@/lib/format";
import { usePref } from "@/lib/prefs";
import { usePathname } from "next/navigation";

export function PageHead({ title, sub, children }: { title: ReactNode; sub?: ReactNode; children?: ReactNode }) {
  return (
    <header className="page">
      <h1>{title}</h1>
      {sub != null && <div className="sub">{sub}</div>}
      {children && <div className="filters">{children}</div>}
    </header>
  );
}

type CardProps = { title?: ReactNode; hint?: ReactNode; span?: 3 | 4 | 5 | 6 | 7 | 8 | 12; className?: string; children?: ReactNode };

export function Card({ title, hint, span = 12, className = "", children }: CardProps) {
  return (
    <section className={`card span-${span} ${className}`}>
      {title != null && <h2>{title}</h2>}
      {hint != null && <p className="hint">{hint}</p>}
      {children}
    </section>
  );
}

/** A card that folds to its heading, remembered per page in this browser. `panel` names it. `openWhen` opens it
 *  whenever it turns true (something in it needs reading), whatever was remembered, until it is folded by hand: the
 *  remembered fold is left as it was for the next visit. */
export function FoldCard({ panel, title, hint, span = 12, className = "", startClosed = false, openWhen = false, children }:
  CardProps & { panel: string; title: ReactNode; startClosed?: boolean; openWhen?: boolean }) {
  const [stored, store] = usePref(`ai-audit-panel:${usePathname()}:${panel}`);
  const id = useId();
  const [was, setWas] = useState(false);
  const [opened, setOpened] = useState(false);
  if (openWhen !== was) { setWas(openWhen); if (openWhen) setOpened(true); }
  const open = opened || (stored === "" ? !startClosed : stored === "1");
  const flip = () => { setOpened(false); store(open ? "0" : "1"); };
  return (
    <section className={`card fold span-${span} ${className}`}>
      <h2>
        <button type="button" aria-expanded={open} aria-controls={id} onClick={flip}>
          <span>{title}</span><ChevronDown size={14} aria-hidden="true" />
        </button>
      </h2>
      {open && <div id={id}>{hint != null && <p className="hint">{hint}</p>}{children}</div>}
    </section>
  );
}

/** An info icon that shows *children* on hover or keyboard focus; Escape hides it again. *label* names the icon for
 * screen readers, which also read the text through aria-describedby. */
export function InfoTip({ label, children }: { label: string; children: ReactNode }) {
  const id = useId();
  return (
    <span className="infotip">
      <button type="button" aria-label={label} aria-describedby={id}
        onKeyDown={(e) => { if (e.key === "Escape") e.currentTarget.blur(); }}>
        <Info size={13} strokeWidth={2} aria-hidden="true" />
      </button>
      <span role="tooltip" id={id}>{children}</span>
    </span>
  );
}

export function Kpi({ label, value, note, info, span = 3 }: {
  label: ReactNode; value: ReactNode; note?: ReactNode; info?: ReactNode; span?: 3 | 4 | 6;
}) {
  return (
    <div className={`card kpi span-${span}`}>
      <div className="label">{label}{info != null && <InfoTip label={`About ${typeof label === "string" ? label.toLowerCase() : "this number"}`}>{info}</InfoTip>}</div>
      <div className="value">{value}</div><div className="note">{note}</div>
    </div>
  );
}

export const Grid = ({ children, label }: { children: ReactNode; label?: string }) =>
  <div className="grid" role={label ? "group" : undefined} aria-label={label}>{children}</div>;

export function Severity({ value }: { value: string | null | undefined }) {
  const s = String(value || "INFO").toUpperCase();
  const known = (SEVERITIES as readonly string[]).includes(s) ? s.toLowerCase() : "info";
  return <span className={`sev sev-${known}`}>{s.toLowerCase()}</span>;
}

const RUN_TONE: Record<string, string> = {
  success: "ok", completed: "ok", failed: "critical", partial_success: "warn", running: "warn", pending: "warn",
};
export const RunStatus = ({ value }: { value: string | null | undefined }) =>
  <span className={`status ${RUN_TONE[value ?? ""] ?? ""}`}>{words(value)}</span>;

export const Badge = ({ children, title }: { children: ReactNode; title?: string }) => <span className="badge" title={title}>{children}</span>;
export const Empty = ({ children }: { children: ReactNode }) => <div className="empty">{children}</div>;

/** What a page shows before its data: the error if the read failed, else "Loading…". */
export function Waiting({ error }: { error?: string }) {
  return error ? <div className="empty err" role="alert">Could not load this: {error}</div> : <Empty>Loading…</Empty>;
}

/** A refresh that failed over data already on the page: the data stays, and this says it is old. */
export const StaleNote = ({ error }: { error?: string }) =>
  error ? <p className="err" role="alert">Could not refresh: {error}</p> : null;

/** A signed change, coloured by whether more is worse. */
export function Delta({ n, moreIsWorse = true }: { n: number; moreIsWorse?: boolean }) {
  if (!n) return <span className="muted">±0</span>;
  const bad = (n > 0) === moreIsWorse;
  return <span className={bad ? "delta-up" : "delta-down"}>{n > 0 ? "+" : "−"}{Math.abs(n).toLocaleString()}</span>;
}

/** A select with a label. `options` maps each value to its count, or to null for none shown; `names` says a value in
 *  other words. */
export function Pick({ label, value, onChange, options, all = "all", names = {} }: {
  label: string; value: string; onChange: (v: string) => void; options: Record<string, number | null>; all?: string | null;
  names?: Record<string, string>;
}) {
  const keys = Object.keys(options);
  return (
    <label>{label}{" "}
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        {all !== null && <option value="">{all}</option>}
        {/* a value from the URL the facets don't list stays selected rather than silently reading as "all" */}
        {value && !keys.includes(value) && <option value={value}>{names[value] ?? words(value)}</option>}
        {keys.map((k) => <option key={k} value={k}>{names[k] ?? words(k)}{options[k] == null ? "" : ` (${options[k].toLocaleString()})`}</option>)}
      </select>
    </label>
  );
}
