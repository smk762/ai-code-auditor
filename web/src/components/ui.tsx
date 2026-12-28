"use client";
// The small shared pieces: cards, number tiles, badges, notes. Classes are in src/app/globals.css.
import { ChevronDown } from "lucide-react";
import { isValidElement, type ReactNode, useId, useState } from "react";
import { SEVERITIES, words } from "@/lib/format";
import { type Term, termName } from "@/lib/glossary";
import { InfoTip } from "./InfoTip";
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

export { InfoTip };

/** An info tip for a heading: `term` is a glossary key (lib/glossary), `info` is words of the page's own. Give one. */
export type TipProps = { term?: Term; info?: ReactNode };

/** The info icon after a heading, or nothing when it has neither a term nor words. `of` is the heading, which names
 *  the icon for a screen reader. */
export function Tip({ term, info, of }: TipProps & { of?: ReactNode }) {
  if (info == null && !term) return null;
  const said = textOf(of).replace(/\s+/g, " ").trim();
  const label = `About ${said ? said.toLowerCase() : term ? termName(term) : "this"}`;
  return info != null ? <InfoTip label={label}>{info}</InfoTip> : term ? <InfoTip term={term} label={label} /> : null;
}

/** The words in a heading, whatever it is made of: a heading of several pieces still names its tip. */
export function textOf(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(textOf).join("");
  return isValidElement<{ children?: ReactNode }>(node) ? textOf(node.props.children) : "";
}

/** A card's heading with its info tip beside it. The tip sits outside the <h2>, so the heading's name stays its words. */
function Headed({ term, info, of, after, children }: TipProps & { of: ReactNode; after?: ReactNode; children: ReactNode }) {
  if (info == null && !term) return children;
  return <div className="card-head">{children}<Tip term={term} info={info} of={of} />{after}</div>;
}

type CardProps = TipProps & { id?: string; title?: ReactNode; hint?: ReactNode; span?: 3 | 4 | 5 | 6 | 7 | 8 | 12; className?: string; children?: ReactNode };

export function Card({ id, title, hint, term, info, span = 12, className = "", children }: CardProps) {
  return (
    <section id={id} className={`card span-${span} ${className}`}>
      {title != null && <Headed term={term} info={info} of={title}><h2>{title}</h2></Headed>}
      {hint != null && <p className="hint">{hint}</p>}
      {children}
    </section>
  );
}

/** A card that folds to its heading, remembered per page in this browser. `panel` names it. `openWhen` opens it
 *  whenever it turns true (something in it needs reading), whatever was remembered, until it is folded by hand: the
 *  remembered fold is left as it was for the next visit. */
export function FoldCard({ panel, title, hint, term, info, span = 12, className = "", startClosed = false, openWhen = false, children }:
  CardProps & { panel: string; title: ReactNode; startClosed?: boolean; openWhen?: boolean }) {
  const [stored, store] = usePref(`ai-audit-panel:${usePathname()}:${panel}`);
  const id = useId();
  const [was, setWas] = useState(false);
  const [opened, setOpened] = useState(false);
  if (openWhen !== was) { setWas(openWhen); if (openWhen) setOpened(true); }
  const open = opened || (stored === "" ? !startClosed : stored === "1");
  const flip = () => { setOpened(false); store(open ? "0" : "1"); };
  const tipped = info != null || !!term;
  return (
    <section className={`card fold span-${span} ${className}`}>
      {/* with a tip, the arrow goes after it (title, tip, arrow): a second way to press the same button, for a pointer only */}
      <Headed term={term} info={info} of={title}
        after={<button type="button" className="fold-mark" tabIndex={-1} aria-hidden="true" data-open={open} onClick={flip}><ChevronDown size={14} /></button>}>
        <h2>
          <button type="button" aria-expanded={open} aria-controls={id} onClick={flip}>
            <span>{title}</span>{tipped || <ChevronDown size={14} aria-hidden="true" />}
          </button>
        </h2>
      </Headed>
      {open && <div id={id}>{hint != null && <p className="hint">{hint}</p>}{children}</div>}
    </section>
  );
}

export function Kpi({ label, value, note, term, info, span = 3 }: TipProps & {
  label: ReactNode; value: ReactNode; note?: ReactNode; span?: 3 | 4 | 6;
}) {
  return (
    <div className={`card kpi span-${span}`}>
      <div className="label">{label}<Tip term={term} info={info} of={label} /></div>
      <div className="value">{value}</div><div className="note">{note}</div>
    </div>
  );
}

/** A table heading. `num` right-aligns it over figures; `term` or `info` puts an info tip after it. With `sort` the
 *  heading is a button that sorts by its column: `dir` is how the table is sorted by it now, if it is. */
export function Th({ children, num, term, info, className = "", sort }: TipProps & {
  children?: ReactNode; num?: boolean; className?: string; sort?: { dir?: "asc" | "desc"; turn: () => void };
}) {
  return (
    <th scope="col" className={`${num ? "num" : ""} ${className}`.trim() || undefined}
      aria-sort={sort ? (sort.dir === "asc" ? "ascending" : sort.dir === "desc" ? "descending" : "none") : undefined}>
      {sort ? <button type="button" className="sort" onClick={sort.turn}>{children}</button> : children}
      {/* beside the button, not in it: the arrow is no part of the heading's name, and aria-sort already says it */}
      {sort?.dir && <span aria-hidden="true">{sort.dir === "asc" ? " ↑" : " ↓"}</span>}
      <Tip term={term} info={info} of={children} />
    </th>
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
  success: "ok", completed: "ok", failed: "critical", timed_out: "critical", partial_success: "warn", running: "warn", pending: "warn",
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
  const listed = keys.includes(value);
  return (
    <label>{label}{" "}
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        {all !== null && <option value="">{all}</option>}
        {/* a value from the URL the facets don't list stays selected rather than silently reading as "all"; with no
            `all` option, an empty value needs one of its own or the browser shows the first key instead */}
        {!listed && (all === null || value !== "") && <option value={value}>{value ? names[value] ?? words(value) : "—"}</option>}
        {keys.map((k) => <option key={k} value={k}>{names[k] ?? words(k)}{options[k] == null ? "" : ` (${options[k].toLocaleString()})`}</option>)}
      </select>
    </label>
  );
}
