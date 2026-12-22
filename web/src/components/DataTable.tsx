// The app's plain table, drawn from a list of columns (lib/table.ts). The same list feeds the "View data" window
// and its downloads, so say a table's columns once and hand them to both.
import type { ReactNode } from "react";
import { cellText, type Column, valueOf } from "@/lib/table";
import { Th } from "./ui";

export type { Column } from "@/lib/table";

/** A table from `columns` and `rows`, with one line in it when there are none. A column with `term` or `info` has an
 *  info tip on its heading. `label` names the table for a screen reader and makes its box scroll by keyboard. */
export function DataTable<T>({ columns, rows, keyOf, empty = "none", id, label, className = "" }: {
  columns: readonly Column<T>[]; rows: readonly T[]; keyOf?: (row: T) => string; empty?: ReactNode; id?: string; label?: string; className?: string;
}) {
  const kind = (c: Column<T>) => [c.num ? "num" : "", c.wide ? "longtext" : ""].filter(Boolean).join(" ") || undefined;
  return (
    <div className={`table-wrap ${className}`.trim()} id={id} {...(label ? { role: "region", "aria-label": label, tabIndex: 0 } : {})}>
      <table>
        <thead><tr>{columns.map((c) => <Th key={c.key} num={c.num} term={c.term} info={c.info}>{c.label}</Th>)}</tr></thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={keyOf?.(r) ?? i}>{columns.map((c) => <td key={c.key} className={kind(c)}>{c.render ? c.render(r) : cellText(valueOf(c, r))}</td>)}</tr>
          ))}
          {!rows.length && <tr><td colSpan={columns.length} className="muted">{empty}</td></tr>}
        </tbody>
      </table>
    </div>
  );
}
